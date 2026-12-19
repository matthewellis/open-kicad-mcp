# SPDX-License-Identifier: Apache-2.0
"""Plots of a saved board, checked against the positions, holes and layers of the fixture."""

from __future__ import annotations

import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import pytest

from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import Node, build, sym
from tests.helpers import Tools
from tests.kicad.test_cli import fake_cli

from .boards import PLATED, UNPLATED, footprint, write_fab_project, write_fab_variant_project
from .conftest import KiCadTools
from .fixtures import edit
from .test_netlist_and_plots import read_pdf

FABRICATION = ["F.Cu", "B.Cu", "F.Mask", "B.Mask", "F.SilkS", "B.SilkS", "Edge.Cuts"]
#: Pad centres of R1 at (120, 100) and the via, in mm.
VIA = (115.0, -105.08)
Hit = tuple[float, float]


def read_excellon(path: Path) -> tuple[dict[float, list[Hit]], str]:
    """Hole positions by diameter, and the unit. Reads KiCad's decimal format only."""
    tools: dict[str, float] = {}
    holes: dict[float, list[Hit]] = {}
    unit, tool = "", ""
    for line in path.read_text().splitlines():
        if line in ("METRIC", "INCH"):
            unit = line
        elif found := re.fullmatch(r"(T\d+)C([\d.]+)", line):
            tools[found[1]] = float(found[2])
        elif re.fullmatch(r"T[1-9]\d*", line):
            tool = line
        elif found := re.fullmatch(r"X(-?[\d.]+)Y(-?[\d.]+)", line):
            holes.setdefault(tools[tool], []).append((float(found[1]), float(found[2])))
    return holes, unit


def counts(path: Path) -> dict[float, int]:
    return {size: len(hits) for size, hits in read_excellon(path)[0].items()}


def flashes(path: Path) -> set[Hit]:
    """Where a Gerber file flashes its apertures, in mm."""
    text = path.read_text()
    assert "%MOMM*%" in text
    form = re.search(r"%FSLAX4(\d)Y4\d\*%", text)
    assert form is not None
    scale = 10 ** int(form[1])
    x = y = 0.0
    found: set[Hit] = set()
    for a, b, code in re.findall(r"^(?:X(-?\d+))?(?:Y(-?\d+))?D0([123])\*$", text, re.M):
        x, y = int(a) / scale if a else x, int(b) / scale if b else y
        if code == "3":
            found.add((round(x, 4), round(y, 4)))
    return found


def near(hits: set[Hit], x: float, y: float, margin: float = 2.5) -> bool:
    return any(abs(a - x) <= margin and abs(b - y) <= margin for a, b in hits)


def tree(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def names(files: list[str]) -> list[str]:
    return sorted(Path(f).name for f in files)


def with_origin(root: Node) -> None:
    setup = root.find("setup")
    assert setup is not None
    setup.insert_before(next(iter(setup.nodes())), build("aux_axis_origin", 105, 127))


def with_dnp(root: Node) -> None:
    part = footprint(root, "R2")
    attributes = part.find("attr")
    assert attributes is not None
    part.replace(attributes, build("attr", sym("smd"), sym("dnp")))


def with_fab_outline(root: Node) -> None:
    part = footprint(root, "R2")
    corners = (build("start", -1, -0.6), build("end", 1, 0.6))
    stroke = build("stroke", build("width", 0.1), build("type", sym("solid")))
    outline = build("fp_rect", *corners, stroke, build("fill", False), build("layer", "F.Fab"))
    part.insert_before(next(part.find_all("pad")), outline)


def codes(result: dict[str, Any]) -> list[str]:
    return [w["code"] for w in result["warnings"]]


# Gerbers ----------------------------------------------------------------------------------------


@pytest.mark.kicad
async def test_scn_sc_exp_001(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p", major=tools.major)
    before = tree(project.folder)
    output = tmp_path / "fab"
    done = await tools.ok("export_gerbers", board=str(project.board), output=str(output))
    assert sorted(done["layers"]) == sorted(FABRICATION)
    assert names(done["gerber_files"]) == sorted(
        [
            *("demo-F_Cu.gtl", "demo-B_Cu.gbl", "demo-F_Mask.gts", "demo-B_Mask.gbs"),
            *("demo-F_Silkscreen.gto", "demo-B_Silkscreen.gbo", "demo-Edge_Cuts.gm1"),
        ]
    )
    assert Path(done["job_file"]).name == "demo-job.gbrjob"
    assert names(done["drill_files"]) == ["demo-NPTH.drl", "demo-PTH.drl"]
    assert {f["path"] for f in done["files"]} == {str(p) for p in output.iterdir()}
    assert all(f["bytes"] == Path(f["path"]).stat().st_size for f in done["files"])
    # Where things are: R1 and the via on top, R3 only on the back, the hole H1 not plated.
    top, bottom = flashes(output / "demo-F_Cu.gtl"), flashes(output / "demo-B_Cu.gbl")
    assert near(top, 120, -100)
    assert near(top, 120, -105.08)
    assert VIA in top
    assert VIA in bottom
    assert near(bottom, 115, -97)
    assert not near(top, 115, -97)
    assert counts(output / "demo-PTH.drl") == PLATED
    assert counts(output / "demo-NPTH.drl") == UNPLATED
    plated, unit = read_excellon(output / "demo-PTH.drl")
    assert (plated[0.4], unit) == ([VIA], "METRIC")
    assert read_excellon(output / "demo-NPTH.drl")[0][2.0] == [(125.0, -108.0)]
    assert "%TF.FileFunction,Copper,L1,Top*%" in (output / "demo-F_Cu.gtl").read_text()
    # The GND zone of the fixture was never filled.
    (warning,) = done["warnings"]
    assert warning["code"] == "zones_not_filled"
    assert "/GND on B.Cu" in warning["message"]
    assert tree(project.folder) == before


@pytest.mark.kicad
async def test_scn_sc_exp_002_and_003(tools: KiCadTools, tmp_path: Path) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    one, plain, bad = (tmp_path / n for n in ("one", "plain", "bad"))
    done = await tools.ok("export_gerbers", board=board, output=str(one), layers=["F.Cu"])
    assert names(done["gerber_files"]) == ["demo-F_Cu.gtl"]
    assert len(done["drill_files"]) == 2
    error = await tools.fail(
        "export_gerbers", board=board, output=str(bad), layers=["F.Cu", "Bogus.Layer"]
    )
    assert (error["kind"], error["unknown"]) == ("invalid_argument", ["Bogus.Layer"])
    assert not bad.exists()
    done = await tools.ok("export_gerbers", board=board, output=str(plain), protel_extensions=False)
    assert {Path(f).suffix for f in done["gerber_files"]} == {".gbr"}


def _stub(tmp_path: Path, install: SandboxInstall, when: str, then: str) -> Tools:
    """The real kicad-cli, except that ``then`` runs after a command that contains ``when``."""
    body = (
        f"code = subprocess.call([{str(install.cli)!r}, *args])\n"
        "out = args[args.index('--output') + 1] if '--output' in args else None\n"
        f"if out and {when!r} in args:\n    {then}\n"
        "sys.exit(code)\n"
    )
    return Tools(tmp_path, kicad_cli=fake_cli(tmp_path, body))


@pytest.mark.kicad
@pytest.mark.skipif(sys.platform == "win32", reason="the stub is a script")
async def test_scn_sc_exp_004(
    tools: KiCadTools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    """The plots succeed and then the drill files fail: the old set stays as it was."""
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    output = tmp_path / "fab"
    output.mkdir()
    (output / "demo-F_Cu.gtl").write_text("old")
    empty = "[os.unlink(os.path.join(out, n)) for n in os.listdir(out)]"
    broken = _stub(tmp_path, kicad_install, "drill", empty)
    error = await broken.fail("export_gerbers", board=board, output=str(output))
    assert (error["kind"], error["reason"]) == ("external_tool_failed", "no_output")
    assert error["command"] == "pcb export drill"
    assert tree(output) == {"demo-F_Cu.gtl": b"old"}
    missing = tmp_path / "new"
    await broken.fail("export_gerbers", board=board, output=str(missing))
    assert not missing.exists()


@pytest.mark.kicad
@pytest.mark.skipif(sys.platform == "win32", reason="the stub is a script")
async def test_scn_sc_exp_040_gerbers(
    tools: KiCadTools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    stub = _stub(tmp_path, kicad_install, "export", "sys.exit(1)")
    done = await stub.ok("export_gerbers", board=board, output=str(tmp_path / "fab"))
    assert codes(done).count("kicad_cli_nonzero_exit") == 2
    assert [run["exit_code"] for run in done["kicad_cli"]] == [1, 1]


@pytest.mark.kicad
@pytest.mark.skipif(sys.platform == "win32", reason="the stub is a script")
async def test_a_missing_layer_is_not_a_success(
    tools: KiCadTools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    lose = "os.unlink(next(os.path.join(out, n) for n in os.listdir(out) if 'B_Cu' in n))"
    stub = _stub(tmp_path, kicad_install, "gerbers", lose)
    error = await stub.fail("export_gerbers", board=board, output=str(tmp_path / "fab"))
    assert error["reason"] == "unexpected_file_count"
    assert not (tmp_path / "fab").exists()


@pytest.mark.kicad
async def test_scn_sc_exp_005_to_007(tools: KiCadTools, tmp_path: Path) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    output = tmp_path / "out" / "one.gbr"
    args = {"board": board, "output": str(output), "mode": "single_file"}
    done = await tools.ok("export_gerbers", **args, layers=["F.Cu", "B.Cu"])
    assert list(output.parent.iterdir()) == [output]
    assert done["emulated_single_file"] is (tools.major >= 10)
    assert done["layers"] == ["F.Cu", "B.Cu"]
    assert done["drill_files"] is None
    both = flashes(output)
    assert near(both, 120, -100)
    assert near(both, 115, -97)
    error = await tools.fail("export_gerbers", **args)
    assert (error["kind"], error["field"]) == ("invalid_argument", "layers")


@pytest.mark.kicad
async def test_origins(tools: KiCadTools, tmp_path: Path) -> None:
    """Plots and drill files always share one origin, or the fab drills in the wrong place."""
    project = write_fab_project(tmp_path / "p", major=tools.major)
    edit(project.board, with_origin)
    args = {"board": str(project.board), "output": str(tmp_path / "a")}
    moved = (10.0, 21.92)
    done = await tools.ok("export_gerbers", **args, use_drill_file_origin=True, precision=5)
    assert done["drill"]["origin"] == "plot"
    assert moved in flashes(tmp_path / "a" / "demo-F_Cu.gtl")
    assert read_excellon(tmp_path / "a" / "demo-PTH.drl")[0][0.4] == [moved]
    done = await tools.ok("export_gerbers", **args)
    assert done["drill"]["origin"] == "absolute"
    assert VIA in flashes(tmp_path / "a" / "demo-F_Cu.gtl")
    assert read_excellon(tmp_path / "a" / "demo-PTH.drl")[0][0.4] == [VIA]


@pytest.mark.kicad
async def test_board_plot_settings(tools: KiCadTools, tmp_path: Path) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    output = tmp_path / "fab"
    args = {"board": board, "output": str(output), "layer_selection": "board_plot_settings"}
    done = await tools.ok("export_gerbers", **args)
    assert len(done["layers"]) == len(done["gerber_files"]) > 0
    assert "layers_not_identified" not in codes(done)
    error = await tools.fail("export_gerbers", **args, x2=False)
    assert error["fields"] == ["x2"]


@pytest.mark.kicad
async def test_scn_sc_exp_038_and_039(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p", major=tools.major)
    (project.folder / "~demo.kicad_pcb.lck").write_text("{}")
    output = tmp_path / "fab"
    output.mkdir()
    (output / "stale.txt").write_text("s")
    args = {"board": str(project.board), "output": str(output)}
    done = await tools.ok("export_gerbers", **args)
    assert "open_in_kicad" in codes(done)
    assert "stale.txt" not in names([f["path"] for f in done["files"]])
    before = tree(output)
    assert before["stale.txt"] == b"s"
    error = await tools.fail("export_gerbers", **args, overwrite=False)
    assert error["kind"] == "conflict"
    assert tree(output) == before


async def test_scn_sc_exp_020_036_and_037_gerbers(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=tmp_path / "no-such-cli")
    project = write_fab_project(tmp_path / "p")
    board = str(project.board)
    error = await tools.fail("export_gerbers", board=board, output=str(tmp_path / "fab"))
    assert (error["kind"], error["reason"]) == ("external_tool_failed", "kicad_cli_not_found")
    missing = str(tmp_path / "none.kicad_pcb")
    error = await tools.fail("export_gerbers", board=missing, output=str(tmp_path / "fab"))
    assert error["kind"] == "not_found"
    error = await tools.fail("export_gerbers", output=str(tmp_path / "fab"))
    assert error["kind"] == "invalid_argument"
    link = tmp_path / "link.svg"
    link.symlink_to(project.board)
    for target in (project.schematic, link):
        error = await tools.fail("export_pcb_svg", board=board, output=str(target))
        assert error["reason"] == "output_is_design_file"
    outside = await tools.fail("export_gerbers", board=board, output="/etc/okm")
    assert outside["kind"] == "path_not_allowed"
    assert not (tmp_path / "fab").exists()


@pytest.mark.kicad
async def test_scn_sc_inv_exp_016_018_and_019(tools: KiCadTools, tmp_path: Path) -> None:
    output = tmp_path / "fab"
    if tools.major < 10:
        board = str(write_fab_project(tmp_path / "p", major=9).board)
        args = {"board": board, "output": str(output), "layers": ["B.Cu"]}
        for more in ({"variant": "Lite"}, {"check_zones": True}):
            error = await tools.fail("export_gerbers", **args, **more)
            assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10")
        assert not output.exists()
        done = await tools.ok("export_gerbers", **args, plot_invisible_text=True)
        assert "--plot-invisible-text" in done["kicad_cli"][0]["argv"]
        return
    project = write_fab_variant_project(tmp_path / "p")
    edit(project.board, with_fab_outline)
    before = tree(project.folder)
    board = str(project.board)
    error = await tools.fail(
        "export_gerbers", board=board, output=str(output), plot_invisible_text=True
    )
    assert error["capability"] == "cli_plot_invisible_text"
    assert not output.exists()
    # KiCad fills the zone for the export only.
    for name, check in (("a", False), ("b", True)):
        done = await tools.ok(
            "export_gerbers",
            board=board,
            output=str(tmp_path / name),
            layers=["B.Cu"],
            check_zones=check,
        )
        assert done["zones_checked"] is check
        assert ("zones_not_filled" in codes(done)) is not check
    empty, filled = ((tmp_path / n / "demo-B_Cu.gbl").read_text() for n in "ab")
    assert filled.count("G36*") > empty.count("G36*")
    # KiCad 10.0.6 crosses out only what the board itself marks DNP, whatever the variant says.
    plots: list[int] = []
    options = {"layers": ["F.Fab"], "crossout_dnp_on_fab_layers": True}
    for name, variant in (("v", "Lite"), ("base", None)):
        args = {"board": board, "output": str(tmp_path / name), "variant": variant}
        done = await tools.ok("export_gerbers", **args, **options)
        assert ("variant_dnp_not_applied" in codes(done)) is (variant is not None)
        plots.append((tmp_path / name / "demo-F_Fab.gbr").read_text().count("D01*"))
        if variant is not None:
            assert "--variant" in done["kicad_cli"][0]["argv"]
            edit(project.board, with_dnp)
            before = tree(project.folder)
    assert plots[0] < plots[1]
    error = await tools.fail("export_gerbers", board=board, output=str(output), variant="Pro")
    assert (error["kind"], error["registered"]) == ("invalid_argument", ["Lite"])
    assert tree(project.folder) == before


# PDF, SVG, DXF and PostScript -------------------------------------------------------------------


@pytest.mark.kicad
async def test_scn_sc_exp_009_and_010(tools: KiCadTools, tmp_path: Path) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    for kind in ("pdf", "svg"):
        output = tmp_path / "x" / f"out.{kind}"
        done = await tools.ok(
            f"export_pcb_{kind}", board=board, output=str(output), black_and_white=True
        )
        assert done["black_and_white"] is True
        assert [f["path"] for f in done["files"]] == [str(output)]
        assert output.read_bytes().startswith(b"%PDF" if kind == "pdf" else b"<?xml")
    error = await tools.fail(
        "export_pcb_pdf", board=board, output=str(tmp_path / "n.pdf"), layers=["Nope"]
    )
    assert error["kind"] == "invalid_argument"
    three = ["F.Cu", "B.Cu", "Edge.Cuts"]
    args = {"board": board, "layers": three}
    folder = tmp_path / "apart"
    done = await tools.ok("export_pcb_pdf", **args, output=str(folder), mode="separate")
    assert names([f["path"] for f in done["files"]]) == [
        *("demo-B_Cu.pdf", "demo-Edge_Cuts.pdf", "demo-F_Cu.pdf")
    ]
    error = await tools.fail(
        "export_pcb_pdf", **args, output=str(tmp_path / "a.pdf"), mode="separate"
    )
    assert error["kind"] == "invalid_argument"
    pages = tmp_path / "pages.pdf"
    await tools.ok("export_pcb_pdf", **args, output=str(pages), mode="multipage")
    assert read_pdf(pages)[0] == 3


@pytest.mark.kicad
async def test_common_layers_reach_a_single_plot(tools: KiCadTools, tmp_path: Path) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    sizes: list[int] = []
    for common in ([], ["Edge.Cuts"]):
        output = tmp_path / f"{len(common)}.svg"
        args = {"layers": ["F.Cu"], "common_layers": common, "output": str(output)}
        done = await tools.ok("export_pcb_svg", board=board, **args)
        assert done["layers"] == ["F.Cu"]
        sizes.append(output.stat().st_size)
    assert sizes[0] < sizes[1]


@pytest.mark.kicad
async def test_scn_sc_exp_011(tools: KiCadTools, tmp_path: Path) -> None:
    """The outline of the fixture is 22 x 15 mm."""
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    output = tmp_path / "b.svg"
    args = {"board": board, "output": str(output), "page_size": "board_only"}
    await tools.ok("export_pcb_svg", **args, layers=["Edge.Cuts"], exclude_drawing_sheet=True)
    box = (ElementTree.parse(output).getroot().get("viewBox") or "").split()
    assert float(box[2]) == pytest.approx(22, abs=1)
    assert float(box[3]) == pytest.approx(15, abs=1)


def dxf_extent(path: Path) -> tuple[float, float]:
    lines = [x.strip() for x in path.read_text().split("ENTITIES\n", 1)[1].splitlines()]
    lines = lines[: lines.index("ENDSEC")]
    pairs = list(zip(lines[::2], lines[1::2], strict=False))
    xs = [float(value) for code, value in pairs if code in ("10", "11")]
    ys = [float(value) for code, value in pairs if code in ("20", "21")]
    return max(xs) - min(xs), max(ys) - min(ys)


@pytest.mark.kicad
async def test_scn_sc_exp_012(tools: KiCadTools, tmp_path: Path) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    folder = tmp_path / "dxf"
    args = {"board": board, "layers": ["F.Cu", "Edge.Cuts"]}
    done = await tools.ok("export_pcb_dxf", **args, output=str(folder))
    assert names([f["path"] for f in done["files"]]) == ["demo-Edge_Cuts.dxf", "demo-F_Cu.dxf"]
    outline = folder / "demo-Edge_Cuts.dxf"
    assert dxf_extent(outline) == pytest.approx((22, 15), abs=0.2)
    # KiCad 10 states the unit; later KiCad 9 releases may too.
    stated = re.search(r"\$INSUNITS\s+70\s+4\s", outline.read_text()) is not None
    assert stated or tools.major < 10
    assert ("dxf_units_not_stated" in codes(done)) is not stated
    inches = tmp_path / "in"
    await tools.ok("export_pcb_dxf", **args, output=str(inches), output_units="in")
    extent = dxf_extent(inches / "demo-Edge_Cuts.dxf")
    assert extent == pytest.approx((22 / 25.4, 15 / 25.4), abs=0.01)
    error = await tools.fail("export_pcb_dxf", board=board, output=str(folder))
    assert error["kind"] == "invalid_argument"
    error = await tools.fail("export_pcb_dxf", **args, output=str(folder), use_kicad_font=True)
    assert error["capability"] == "cli_dxf_kicad_font"


@pytest.mark.kicad
async def test_scn_sc_inv_exp_021(tools: KiCadTools, tmp_path: Path) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    args = {"board": board, "layers": ["Edge.Cuts"]}
    if tools.major < 10:
        for kind in ("pdf", "svg", "dxf"):
            error = await tools.fail(
                f"export_pcb_{kind}", **args, output=str(tmp_path / "a"), scale=2
            )
            assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10")
        assert not (tmp_path / "a").exists()
        return
    look = {"background_color": "#FFFFFF", "exclude_property_popups": True}
    done = await tools.ok("export_pcb_pdf", **args, output=str(tmp_path / "a.pdf"), scale=2, **look)
    argv = done["kicad_cli"]["argv"]
    assert argv[argv.index("--scale") + 1] == "2"
    assert {"--bg-color", "--no-property-popups"} <= set(argv)
    await tools.ok("export_pcb_svg", **args, output=str(tmp_path / "a.svg"), scale=2)
    file = tmp_path / "a.dxf"
    await tools.ok("export_pcb_dxf", **args, output=str(file), mode="single", scale=2)
    assert dxf_extent(file) == pytest.approx((44, 30), abs=0.3)


@pytest.mark.kicad
async def test_scn_sc_inv_exp_003_and_004(tools: KiCadTools, tmp_path: Path) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    output = tmp_path / "ps"
    args: dict[str, Any] = {"board": board, "output": str(output), "layers": ["F.Cu", "B.Cu"]}
    if tools.major < 10:
        error = await tools.fail("export_pcb_ps", **args)
        assert (error["kind"], error["capability"], error["required_version"]) == (
            *("unsupported_capability", "cli_pcb_export_ps", "10"),
        )
        assert not output.exists()
        return
    done = await tools.ok("export_pcb_ps", **args, x_scale=1.002, track_width_correction=-0.01)
    assert done["scale"] == {"x": 1.002, "y": 1.0}
    assert len(done["files"]) == 2
    assert all(Path(f["path"]).read_bytes().startswith(b"%!PS") for f in done["files"])
    argv = done["kicad_cli"]["argv"]
    assert argv[argv.index("--x-scale-factor") + 1] == "1.002"
    assert argv[argv.index("--track-width-correction") + 1] == "-0.01"


@pytest.mark.kicad
async def test_every_switch_is_taken(tools: KiCadTools, tmp_path: Path) -> None:
    """kicad-cli of both versions accepts every option that has no version of its own."""
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    common = {
        "board": board,
        "define_vars": {"A": "b c"},
        **dict.fromkeys(
            [
                *("subtract_soldermask", "hide_dnp_on_fab_layers", "sketch_dnp_on_fab_layers"),
                "crossout_dnp_on_fab_layers",
            ],
            True,
        ),
    }
    text = dict.fromkeys(("exclude_refdes", "exclude_value", "include_border_title"), True)
    pads = {"sketch_pads_on_fab_layers": True}
    look = {
        **dict.fromkeys(("black_and_white", "mirror", "negative"), True),
        "drill_shape": "none",
        "theme": "KiCad Classic",
    }
    layers = ["F.Cu", "F.Fab"]
    gerber = dict.fromkeys(("x2", "netlist_attributes", "aperture_macros"), False)
    out = {n: str(tmp_path / n) for n in ("g", "a.pdf", "a.svg", "a.dxf")}
    await tools.ok("export_gerbers", **common, **text, **pads, **gerber, output=out["g"])
    await tools.ok("export_pcb_pdf", **common, **text, **pads, **look, output=out["a.pdf"])
    svg = {"fit_page_to_board": True}
    await tools.ok("export_pcb_svg", **common, **pads, **look, **svg, output=out["a.svg"])
    dxf = {"use_contours": True, "use_drill_origin": True, "drill_shape": "small"}
    dxf |= {"mode": "single", "layers": layers}
    await tools.ok("export_pcb_dxf", **common, **text, **dxf, output=out["a.dxf"])
    assert Counter(p.name for p in tmp_path.iterdir())["a.dxf"] == 1
