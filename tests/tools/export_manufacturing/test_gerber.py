# SPDX-License-Identifier: Apache-2.0
"""The gerber toolset on hand-written files; no KiCad needed."""

from __future__ import annotations

import re
import zipfile
import zlib
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools
from tests.png import read_png

from .gerber_files import DRILLS, HAND, board_set, evil_zip

SILK = "demo-F_Silkscreen.gto"
TOP = "demo-F_Cu.gtl"


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))


def by_name(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {Path(f["path"]).name: f for f in result["files"]}


def box(value: dict[str, float]) -> tuple[float, ...]:
    return value["min_x"], value["min_y"], value["max_x"], value["max_y"]


async def test_scn_sc_inv_gbr_002(tools: Tools, tmp_path: Path) -> None:
    for index, (name, expected) in enumerate(HAND.items()):
        path = tmp_path / f"{index}.gbr"
        path.write_text(expected.text)
        result = await tools.ok("inspect_gerbers", files=[str(path)], compute_area=True)
        (file,) = result["files"]
        counts = tuple(file["counts"][k] for k in ("flashes", "draws", "arcs", "regions"))
        assert counts == expected.counts, name
        assert box(file["bbox"]) == pytest.approx(expected.box, abs=0.001), name
        assert file["area_mm2"] == pytest.approx(expected.area, abs=0.001), name
        assert {w["code"] for w in file["warnings"]} == expected.warnings, name
        assert result["parse_errors"] == []


async def test_scn_sc_inv_gbr_003(tools: Tools, tmp_path: Path) -> None:
    for index, (name, expected) in enumerate(DRILLS.items()):
        path = tmp_path / f"{index}.drl"
        path.write_text(expected.text)
        (file,) = (await tools.ok("inspect_gerbers", files=[str(path)]))["files"]
        assert file["type"] == "excellon"
        assert file["counts"] is None
        assert file["units"] == expected.units, name
        assert file["format"]["zero_suppression"] == expected.zeros, name
        assert {
            t["tool"]: (t["diameter_mm"], t["hits"], t["slots"], t["plated"])
            for t in file["drill"]["tools"]
        } == expected.tools, name
        assert file["drill"]["total_hits"] == sum(t[1] for t in expected.tools.values())


async def test_inspect_details(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    (folder / "README.txt").write_text("Fab notes")
    plain = await tools.ok("inspect_gerbers", directory=str(folder))
    assert plain["set"] == {"source_kind": "directory", "file_count": 6, "job_file": None}
    files = by_name(plain)
    assert files["README.txt"]["type"] == "unknown"
    assert files["README.txt"]["layer"] is None
    assert files[TOP]["attributes"] is None
    assert files[TOP]["area_mm2"] is None
    assert files[TOP]["layer"] == {
        "function": "Copper,L1,Top",
        "side": "top",
        "polarity": "positive",
        "kicad_layer_guess": "F.Cu",
        "source": "x2",
    }
    full = by_name(await tools.ok("inspect_gerbers", directory=str(folder), detail="full"))[TOP]
    assert [(a["dcode"], a["uses"]) for a in full["apertures"]] == [(10, 2), (11, 1), (12, 1)]
    assert full["attributes"]["nets"] == [
        {"name": "/GND", "objects": 3},
        {"name": "/VIN", "objects": 1},
    ]
    assert [(c["refdes"], c["objects"]) for c in full["attributes"]["components"]] == [("R1", 2)]
    functions = {"SMDPad,CuDef": 2, "ViaPad": 1, "Conductor": 1}
    assert full["attributes"]["aperture_functions"] == functions
    capped = by_name(
        await tools.ok("inspect_gerbers", directory=str(folder), detail="full", max_items=1)
    )[TOP]
    assert len(capped["apertures"]) == len(capped["attributes"]["nets"]) == 1
    assert (capped["aperture_count"], capped["attributes"]["net_count"]) == (3, 2)


async def test_source_query_and_distance(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    lines = (folder / TOP).read_text().splitlines()
    result = await tools.ok(
        "inspect_gerbers",
        directory=str(folder),
        source={"file": TOP, "from_line": 2, "to_line": 4},
        query_point={"layer": "F.Cu", "x": 6, "y": 5},
    )
    assert result["source_text"] == "\n".join(lines[1:4])
    pad, track = result["query_hits"]
    assert (pad["kind"], pad["component"], pad["pin"], pad["net"]) == ("flash", "R1", "2", "/GND")
    assert track["kind"] == "draw"
    assert track["component"] is None
    assert lines[pad["line"] - 1].endswith("D03*")
    assert result["query_hit_count"] == 2

    other = await tools.ok(
        "inspect_gerbers", directory=str(folder), query_point={"file": TOP, "x": 4, "y": 5}
    )
    (first,) = other["query_hits"]
    ids = {"from_object": first["object_id"], "to_object": pad["object_id"]}
    result = await tools.ok("inspect_gerbers", directory=str(folder), distance=ids)
    assert result["distance"] == {"centre_mm": 2, "edge_mm": 1}
    points = {"from": {"x": 0, "y": 0}, "to": {"x": 3, "y": 4}}
    result = await tools.ok("inspect_gerbers", directory=str(folder), distance=points)
    assert result["distance"] == {"centre_mm": 5, "edge_mm": None}


async def test_scn_sc_inv_gbr_005(tools: Tools, tmp_path: Path) -> None:
    before = set(tmp_path.rglob("*"))
    unsafe = [
        evil_zip(tmp_path / "a.zip", "../evil.gbr"),
        evil_zip(tmp_path / "b.zip", "/evil.gbr"),
        evil_zip(tmp_path / "c.zip", "x\\..\\..\\evil.gbr"),
        evil_zip(tmp_path / "d.zip", "link.gbr", 0o120777),
    ]
    for path in unsafe:
        error = await tools.fail("inspect_gerbers", archive=str(path))
        assert (error["kind"], error["reason"]) == ("invalid_argument", "archive_unsafe")
    made = set(tmp_path.rglob("*")) - before - set(unsafe)
    assert all(p.is_relative_to(tools.data_dir) for p in made)
    (tmp_path / "broken.zip").write_text("PK nonsense")
    error = await tools.fail("inspect_gerbers", archive=str(tmp_path / "broken.zip"))
    assert error["reason"] == "archive_unreadable"

    readme = tmp_path / "docs"
    readme.mkdir()
    (readme / "README").write_text("nothing here")
    error = await tools.fail("inspect_gerbers", directory=str(readme))
    assert (error["kind"], error["reason"]) == ("invalid_argument", "no_recognised_files")


async def test_archive_is_read(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    with zipfile.ZipFile(tmp_path / "set.zip", "w") as archive:
        for path in folder.iterdir():
            archive.write(path, f"fab/{path.name}")
    result = await tools.ok("inspect_gerbers", archive=str(tmp_path / "set.zip"))
    assert result["set"]["file_count"] == 5
    assert by_name(result)[TOP]["path"] == f"fab/{TOP}"
    sets = {"set_a": {"directory": str(folder)}, "set_b": {"archive": str(tmp_path / "set.zip")}}
    assert (await tools.ok("compare_gerbers", **sets))["identical"] is True


async def test_bad_arguments(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    source = {"directory": str(folder)}
    cases: list[tuple[dict[str, Any], str, str | None]] = [
        ({}, "invalid_argument", "one_source_required"),
        ({**source, "files": ["x"]}, "invalid_argument", "one_source_required"),
        ({"directory": str(tmp_path / "none")}, "not_found", None),
        ({"files": ["/etc/hosts"]}, "path_not_allowed", None),
        ({"job_file": str(folder / TOP)}, "invalid_argument", "job_file_invalid"),
        (
            {**source, "query_point": {"file": "nope", "x": 0, "y": 0}},
            "invalid_argument",
            "file_not_in_set",
        ),
        (
            {**source, "query_point": {"layer": "In1.Cu", "x": 0, "y": 0}},
            "invalid_argument",
            "file_not_in_set",
        ),
        (
            {**source, "source": {"file": TOP, "from_line": 1, "to_line": 501}},
            "invalid_argument",
            "line_range",
        ),
        (
            {**source, "distance": {"from_object": f"{TOP}#0", "to_object": f"{TOP}#99"}},
            "invalid_argument",
            "unknown_object",
        ),
    ]
    for arguments, kind, reason in cases:
        error = await tools.fail("inspect_gerbers", **arguments)
        assert (error["kind"], error.get("reason")) == (kind, reason), arguments


async def test_job_file_cannot_reach_outside(tools: Tools, tmp_path: Path) -> None:
    job = tmp_path / "x.gbrjob"
    job.write_text(
        '{"Header": {"GenerationSoftware": {}}, "FilesAttributes": [{"Path": "/etc/hosts"}]}'
    )
    assert (await tools.fail("inspect_gerbers", job_file=str(job)))["kind"] == "path_not_allowed"
    job.write_text(
        '{"Header": {"GenerationSoftware": {}}, "FilesAttributes": [{"Path": "gone.gbr"}]}'
    )
    result = await tools.ok("inspect_gerbers", job_file=str(job))
    assert [w["code"] for w in result["warnings"]] == ["missing_file"]


async def test_damaged_file_is_reported(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    with (folder / TOP).open("r+") as stream:
        text = stream.read().replace("D12*", "D77*")
        stream.seek(0)
        stream.write(text)
    result = await tools.ok("inspect_gerbers", directory=str(folder))
    (error,) = result["parse_errors"]
    assert error["file"] == TOP
    assert "D77" in error["message"]
    sets = {"set_a": {"directory": str(folder)}, "set_b": {"directory": str(folder)}}
    result = await tools.ok("compare_gerbers", **sets)
    assert result["identical"] is False
    assert {w["code"] for w in result["warnings"]} == {"parse_error", "incomplete"}


# compare_gerbers


async def compare(tools: Tools, a: Path, b: Path, **options: Any) -> dict[str, Any]:
    sets = {"set_a": {"directory": str(a)}, "set_b": {"directory": str(b)}}
    return await tools.ok("compare_gerbers", **sets, **options)


def statuses(result: dict[str, Any]) -> dict[str, str]:
    return {Path(i["a_file"] or i["b_file"]).name: i["status"] for i in result["layers"]}


async def test_scn_sc_inv_gbr_006_hand_written(tools: Tools, tmp_path: Path) -> None:
    a, b = board_set(tmp_path / "a"), board_set(tmp_path / "b", date="2026-02-02")
    result = await compare(tools, a, b, ignore_attributes=False)
    assert result["identical"] is True
    assert set(statuses(result).values()) == {"identical"}
    assert len(result["layers"]) == 4
    assert all(layer["xor_area_mm2"] == 0 for layer in result["layers"])
    (drill,) = result["drills"]
    assert drill["status"] == "identical"
    assert not any(drill["counts"].values())


async def test_scn_sc_inv_gbr_008(tools: Tools, tmp_path: Path) -> None:
    a = board_set(tmp_path / "a")
    away = board_set(tmp_path / "away", offset=(10, 5))
    assert (await compare(tools, a, away))["identical"] is False
    result = await compare(tools, a, away, align="bbox")
    assert result["identical"] is True
    assert result["alignment"] == {"offset_x": 10, "offset_y": 5}

    partial = board_set(tmp_path / "partial")
    (partial / SILK).unlink()
    result = await compare(tools, a, partial)
    assert result["identical"] is False
    assert statuses(result)[SILK] == "only_in_a"
    assert statuses(await compare(tools, partial, a))[SILK] == "only_in_b"

    wider = board_set(tmp_path / "wider", edge=20.002)
    assert (await compare(tools, a, wider))["identical"] is True
    result = await compare(tools, a, wider, tolerance=0.001)
    assert statuses(result)["demo-Edge_Cuts.gm1"] == "different"


async def test_differences_and_images(tools: Tools, tmp_path: Path) -> None:
    a = board_set(tmp_path / "a")
    b = board_set(tmp_path / "b", via=(15, 6))
    images = tmp_path / "diff"
    result = await compare(tools, a, b, diff_images=str(images), dpi=300)
    assert statuses(result) == {
        "demo-B_Cu.gbl": "different",
        "demo-Edge_Cuts.gm1": "identical",
        TOP: "different",
        SILK: "identical",
    }
    bottom = next(i for i in result["layers"] if i["a_file"].endswith("gbl"))
    assert box(bottom["diff_bbox"]) == pytest.approx((14.7, 4.7, 15.3, 6.3), abs=0.001)
    assert bottom["diff_regions"] == 2
    (moved,) = result["drills"][0]["moved"]
    assert (moved["from"]["y"], moved["to"]["y"], moved["d"]) == (5, 6, 0.3)
    names = ["demo-B_Cu.gbl-diff.png", "demo-F_Cu.gtl-diff.png"]
    assert (
        sorted(Path(p).name for p in result["images"])
        == names
        == sorted(p.name for p in Path(images).iterdir())
    )
    png = read_png((images / names[0]).read_bytes())
    assert (png.width, png.height) == (round(0.6 * 300 / 25.4), round(1.6 * 300 / 25.4))

    resized = board_set(tmp_path / "c", via_drill=0.4)
    (drill,) = (await compare(tools, a, resized))["drills"]
    assert drill["diameter_changed"] == [{"x": 15, "y": 5, "from_d": 0.3, "to_d": 0.4}]


async def test_attribute_changes(tools: Tools, tmp_path: Path) -> None:
    a, b = board_set(tmp_path / "a"), board_set(tmp_path / "b", net="/OUT")
    assert (await compare(tools, a, b))["identical"] is True
    result = await compare(tools, a, b, ignore_attributes=False)
    top = next(i for i in result["layers"] if i["a_file"].endswith(TOP))
    assert (top["status"], top["xor_area_mm2"]) == ("different", 0)
    row = {"net": "/OUT", "component": "R1", "pin": "2", "objects": 1}
    assert row in top["attribute_changes"]["added"]


async def test_explicit_pairs(tools: Tools, tmp_path: Path) -> None:
    a, b = board_set(tmp_path / "a"), board_set(tmp_path / "b")
    (b / TOP).rename(b / "other.gbr")
    result = await compare(tools, a, b, pairing="explicit", pairs=[{"a": TOP, "b": "other.gbr"}])
    assert result["identical"] is True
    assert len(result["layers"]) == 1
    sets = {"set_a": {"directory": str(a)}, "set_b": {"directory": str(b)}, "pairing": "explicit"}
    assert (await tools.fail("compare_gerbers", **sets))["reason"] == "pairs_missing"
    error = await tools.fail("compare_gerbers", **sets, pairs=[{"a": TOP, "b": TOP}])
    assert error["reason"] == "file_not_in_set"
    error = await tools.fail("compare_gerbers", **sets, pairs=[{"a": TOP, "b": "demo-PTH.drl"}])
    assert error["reason"] == "pair_kind"


# render_gerbers


async def test_render_png(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    target = tmp_path / "out" / "board.png"
    result = await tools.ok(
        "render_gerbers", directory=str(folder), output=str(target), dpi=254, background="#102030"
    )
    assert result["files"] == [{"path": str(target), "bytes": target.stat().st_size}]
    assert box(result["bbox_mm"]) == pytest.approx((-0.025, -0.025, 20.025, 10.025), abs=0.001)
    assert result["size_px"] == {
        "width": pytest.approx(200.5, abs=1),
        "height": pytest.approx(100.5, abs=1),
    }
    assert result["layers_drawn"] == [
        "demo-Edge_Cuts.gm1", "demo-B_Cu.gbl", TOP, SILK, "demo-PTH.drl",
    ]  # fmt: skip
    assert result["kicad_cli"] is None
    assert result["source"]["path"] == str(folder)
    png = read_png(target.read_bytes())
    assert png.at(40, 50) == (200, 52, 52, 255)  # the pad of R1 at (4, 5)
    assert png.at(50, 30) == (242, 237, 161, 255)  # silkscreen at (5, 7); Y points up
    assert png.at(100, 20) == (16, 32, 48, 255)


async def test_layers_order_mirror_and_crop(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    layers = [
        {"file": TOP, "color": "blue"},
        {"file": "demo-B_Cu.gbl", "color": "rgb(0, 255, 0)"},
        {"file": SILK, "visible": False},
    ]
    result = await tools.ok(
        "render_gerbers", directory=str(folder), output=str(tmp_path / "x.png"), dpi=254,
        layers=layers, mirror=True, region={"x1": 0, "y1": 0, "x2": 20, "y2": 10},
        background="transparent",
    )  # fmt: skip
    assert result["layers_drawn"] == [TOP, "demo-B_Cu.gbl"]
    png = read_png((tmp_path / "x.png").read_bytes())
    assert (png.width, png.height) == (200, 100)
    assert png.at(200 - 150, 50) == (0, 255, 0, 255)  # the via, bottom copper last on top
    assert png.at(200 - 40, 50) == (0, 0, 255, 255)
    assert png.at(40, 50)[3] == 0


async def test_clear_objects_show_lower_layers(tools: Tools, tmp_path: Path) -> None:
    from .gerber_files import END, HEAD, at

    lower = tmp_path / "lower-B_Cu.gbr"
    lower.write_text(HEAD + "%ADD10R,10X10*%\nD10*\n" + at(0, 0) + END)
    upper = tmp_path / "upper-F_Cu.gbr"
    upper.write_text(
        HEAD + "%ADD10R,10X10*%\n%ADD11C,4*%\n%ADD12C,1*%\nD10*\n" + at(0, 0)
        + "%LPC*%\nD11*\n" + at(0, 0) + "%LPD*%\nD12*\n" + at(0, 0) + END
    )  # fmt: skip
    common = {"files": [str(lower), str(upper)], "dpi": 254, "output": str(tmp_path / "o.png")}
    red, blue, grey = (200, 52, 52, 255), (77, 127, 196, 255), (90, 90, 90, 255)
    await tools.ok("render_gerbers", **common)
    png = read_png((tmp_path / "o.png").read_bytes())
    assert [png.at(x, 50) for x in (10, 37, 50)] == [red, blue, red]
    await tools.ok("render_gerbers", **common, negative_objects="ghost")
    png = read_png((tmp_path / "o.png").read_bytes())
    assert [png.at(x, 50) for x in (10, 37)] == [red, grey]


async def test_dimming(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    await tools.ok(
        "render_gerbers", directory=str(folder), output=str(tmp_path / "d.png"), dpi=508,
        dim_inactive={"active": SILK, "factor": 0.5},
        region={"x1": 0, "y1": 0, "x2": 20, "y2": 10},
    )  # fmt: skip
    png = read_png((tmp_path / "d.png").read_bytes())
    assert png.at(80, 100)[0] == pytest.approx(100, abs=2)
    assert png.at(100, 60) == (242, 237, 161, 255)


async def test_svg_sketch_and_separate_files(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    out = tmp_path / "svg"
    result = await tools.ok(
        "render_gerbers", directory=str(folder), output=str(out), format="svg",
        one_file_per_layer=True, sketch_mode={"flashes": True},
    )  # fmt: skip
    assert len(result["files"]) == 5
    assert result["size_px"] is None
    top = (out / f"{TOP}.svg").read_text()
    groups = re.findall(r'<g data-layer="[^"]*" opacity="1" (fill="[^"]*")( stroke)?', top)
    assert groups == [('fill="#c83434"', ""), ('fill="none"', " stroke")]
    stroked = top[top.index('fill="none"') :]
    assert stroked.count("M") == 3  # two pads and the via
    error = await tools.fail(
        "render_gerbers", directory=str(folder), output=str(out), format="svg",
        one_file_per_layer=True, overwrite=False,
    )  # fmt: skip
    assert (error["kind"], error["reason"]) == ("conflict", "output_exists")


def pdf_content(path: Path) -> tuple[str, str]:
    data = path.read_bytes()
    stream = data[data.index(b"stream\n") + 7 : data.index(b"\nendstream")]
    return data.decode("latin-1"), zlib.decompress(stream).decode("ascii")


async def test_pdf(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    target = tmp_path / "board.pdf"
    region = {"x1": 0, "y1": 0, "x2": 20, "y2": 10}
    await tools.ok(
        "render_gerbers", directory=str(folder), output=str(target), format="pdf", region=region,
        layers=[{"file": TOP, "opacity": 0.5}],
    )  # fmt: skip
    data, content = pdf_content(target)
    width, height = (round((v + 10) * 72 / 25.4, 6) for v in (20, 10))
    assert f"/MediaBox [0 0 {width} {height}]" in data
    assert "/ca 0.5" in data
    # Every cross-reference points at its object.
    table = data[data.rindex("xref\n0") :].splitlines()[3:7]
    for number, row in enumerate(table, 1):
        assert data[int(row[:10]) :].startswith(f"{number} 0 obj")
    assert "3.5 4.3 m 4.5 4.3 l 4.5 5.7 l 3.5 5.7 l h" in content  # the first pad, Y up
    assert "-1 0 0 1 20 0 cm" not in content
    await tools.ok(
        "render_gerbers", directory=str(folder), output=str(target), format="pdf", region=region,
        mirror=True,
    )  # fmt: skip
    assert "-1 0 0 1 20 0 cm" in pdf_content(target)[1]


async def test_highlight_counts(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    common = {"directory": str(folder), "output": str(tmp_path / "h.svg"), "format": "svg"}
    for highlight, count in (
        ({"net": "/GND"}, 4),
        ({"component": "R1"}, 3),
        ({"component": "R1", "net": "/GND"}, 1),
        ({"aperture_attribute": "ViaPad"}, 2),
        ({"net": "nothing"}, 0),
    ):
        result = await tools.ok("render_gerbers", **common, highlight=highlight)
        assert result["highlighted_objects"] == count, highlight
        assert bool(result["warnings"]) is (count == 0)
    plain = tmp_path / "plain.gbr"
    plain.write_text(HAND["standard apertures"].text)
    error = await tools.fail(
        "render_gerbers", files=[str(plain)], output=str(tmp_path / "p.png"),
        highlight={"net": "GND"},
    )  # fmt: skip
    assert (error["kind"], error["reason"]) == ("invalid_argument", "no_attributes")


async def test_render_refusals(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    link = tmp_path / "link.png"
    link.symlink_to(tmp_path / "elsewhere.png")
    out = str(tmp_path / "x.png")
    cases: list[tuple[dict[str, Any], str]] = [
        ({"output": str(tmp_path / "a.kicad_pcb")}, "output_is_design_file"),
        ({"output": str(link)}, "output_is_design_file"),
        ({"output": str(folder)}, "output_is_not_a_file"),
        ({"output": out, "layers": [{"file": "nope"}]}, "file_not_in_set"),
        ({"output": out, "background": "url(#x)"}, "bad_colour"),
        ({"output": out, "format": "pdf", "background": "transparent"}, "pdf_transparent"),
        (
            {"output": out, "dpi": 2400, "region": {"x1": 0, "y1": 0, "x2": 300, "y2": 300}},
            "image_too_large",
        ),
        ({"output": out, "region": {"x1": 1, "y1": 1, "x2": 1, "y2": 5}}, "nothing_to_draw"),
    ]
    for arguments, reason in cases:
        error = await tools.fail("render_gerbers", directory=str(folder), **arguments)
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason)
    assert not Path(out).exists()


async def test_modes(tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    tools = Tools(tmp_path, mode="readonly")
    await tools.ok("inspect_gerbers", directory=str(folder))
    error = await tools.fail(
        "render_gerbers", directory=str(folder), output=str(tmp_path / "x.png")
    )
    assert error["kind"] == "not_permitted"
