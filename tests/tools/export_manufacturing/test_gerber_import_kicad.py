# SPDX-License-Identifier: Apache-2.0
"""import_gerbers_to_board on files kicad-cli exported, loaded back by kicad-cli 9 and 10."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import Node, parse_file
from tests.helpers import Tools

from .gerber_files import board_set
from .test_gerber_kicad import TRACK_WIDTH, VIA, export

pytestmark = pytest.mark.kicad


def _major(install: SandboxInstall) -> int:
    return int(install.version.split(".")[0])


@pytest.fixture
def tools(kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tools:
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    return Tools(tmp_path, kicad_cli=str(kicad_install.cli))


def drc(install: SandboxInstall, board: Path, root: Path) -> dict[str, object]:
    """Load the board in kicad-cli and run its DRC."""
    report = root / f"{board.stem}-drc.json"
    done = subprocess.run(
        [str(install.cli), "pcb", "drc", "--format", "json", "-o", str(report), str(board)],
        env=private_env(root / "drc-env"),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert report.is_file(), done.stdout + done.stderr
    return json.loads(report.read_text())


def copper_tracks(root: Node, layer: str) -> list[Node]:
    return [n for n in root.find_all("segment") if n.value_of("layer") == layer]


def net_name(root: Node, node: Node) -> str:
    """A net's name on either format."""
    value = node.value_of("net") or ""
    rows = {n.get(0): n.get(1) for n in root.find_all("net")}
    return (rows.get(value) or "") if rows else value


async def test_scn_sc_inv_gbr_011(
    kicad_install: SandboxInstall, tools: Tools, tmp_path: Path
) -> None:
    released = export(kicad_install, tmp_path, "released")
    major = _major(kicad_install)
    original = parse_file(tmp_path / "released-project" / "board.kicad_pcb").root
    target = tmp_path / "imported.kicad_pcb"
    result = await tools.ok(
        "import_gerbers_to_board", directory=str(released), output=str(target),
        target_version=str(major),
    )  # fmt: skip
    # Validated by kicad-cli's own load, so no not_validated warning.
    assert "not_validated" not in [w["code"] for w in result["warnings"]]
    report = drc(kicad_install, target, tmp_path)
    assert "violations" in report

    root = parse_file(target).root
    layers = root.find("layers")
    assert layers is not None
    copper = [n.get(0) for n in layers.nodes() if (n.get(0) or "").endswith(".Cu")]
    assert copper == ["F.Cu", "B.Cu"]

    # The outline has the original extents (105, 95) to (127, 110).
    edges = [n for n in root.find_all("gr_line") if n.value_of("layer") == "Edge.Cuts"]
    edges += [n for n in root.find_all("gr_arc") if n.value_of("layer") == "Edge.Cuts"]
    points = [
        (p.get_float(0) or 0.0, p.get_float(1) or 0.0)
        for e in edges for head in ("start", "end") if (p := e.find(head)) is not None
    ]  # fmt: skip
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    assert (min(xs), min(ys), max(xs), max(ys)) == pytest.approx((105, 95, 127, 110), abs=1e-4)

    vias = list(root.find_all("via"))
    assert len(vias) == 1
    assert result["created"]["vias"] == 1
    position = vias[0].find("at")
    assert position is not None
    assert (position.get_float(0), position.get_float(1)) == pytest.approx(VIA)
    assert vias[0].value_of("drill") == "0.3"
    via_layers = vias[0].find("layers")
    assert via_layers is not None
    assert [a.value for a in via_layers.atoms()] == ["F.Cu", "B.Cu"]

    assert len(copper_tracks(root, "F.Cu")) == len(copper_tracks(original, "F.Cu"))
    widths = {t.value_of("width") for t in copper_tracks(root, "F.Cu")}
    assert str(TRACK_WIDTH) in widths

    pad_nets = {
        p.find("net").get(-1)  # type: ignore[union-attr]
        for p in original.walk() if p.head == "pad" and p.find("net") is not None
    }  # fmt: skip
    pad_nets = {n for n in pad_nets if n}
    imported = {net_name(root, n) for n in root.walk() if n.head in ("segment", "via", "gr_poly")}
    assert pad_nets <= imported | {""}
    assert {"/VIN", "/OUT", "/GND"} <= imported
    kinds = {a["kind"] for a in result["approximations"]}
    assert kinds <= {"flash_polygon", "polygon_hole", "net", "draw", "clear", "arc"}


async def test_scn_sc_inv_gbr_012_nine(
    kicad_install: SandboxInstall, tools: Tools, tmp_path: Path
) -> None:
    folder = board_set(tmp_path / "hand")
    target = tmp_path / "hand.kicad_pcb"
    result = await tools.ok(
        "import_gerbers_to_board", directory=str(folder), output=str(target), target_version="9",
        layer_map={"demo-F_Cu.gtl": "F.Cu", "demo-B_Cu.gbl": "B.Cu",
                   "demo-F_Silkscreen.gto": "F.SilkS", "demo-Edge_Cuts.gm1": "Edge.Cuts"},
        flashes_as="pads", regions_as="zones",
    )  # fmt: skip
    assert "not_validated" not in [w["code"] for w in result["warnings"]]
    assert int(parse_file(target).root.value_of("version") or 0) < 20250000
    drc(kicad_install, target, tmp_path)


async def test_ten_format_with_kicad_9(
    kicad_install: SandboxInstall, tools: Tools, tmp_path: Path
) -> None:
    folder = board_set(tmp_path / "hand")
    target = tmp_path / "ten.kicad_pcb"
    result = await tools.ok("import_gerbers_to_board", directory=str(folder), output=str(target))
    codes = [w["code"] for w in result["warnings"]]
    if _major(kicad_install) >= 10:
        assert "not_validated" not in codes
        drc(kicad_install, target, tmp_path)
    else:
        assert "not_validated" in codes
