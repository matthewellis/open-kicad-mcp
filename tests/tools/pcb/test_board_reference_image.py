# SPDX-License-Identifier: Apache-2.0
"""set_board_reference_image on closed boards."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest
from kipy.proto.common.commands import editor_commands_pb2
from PIL import Image

from open_kicad_mcp.kicad.board.images import IMAGE, kicad_dpi, picture_facts
from open_kicad_mcp.kicad.cli import run_drc
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.ipc import KiCadIpc, SeenLiveLatch, resolve_endpoint
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import parse
from tests.helpers import Tools
from tests.kicad.board_fakes import live_board

from .test_board_kicad import live, major
from .test_board_tools import _fresh_latch, empty, empty_board, tools

__all__ = ["_fresh_latch", "empty", "live", "live_board", "major", "tools"]


@pytest.fixture
def kicad_tools(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Tools:
    """Tools whose kicad-cli has a private configuration."""
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    return Tools(tmp_path, kicad_cli=str(kicad_install.cli))


def picture(folder: Path, name: str, size: tuple[int, int], dpi: float | None = None) -> Path:
    path = folder / name
    image = Image.new("RGB", size, (200, 30, 30))
    kind = {"png": "PNG", "jpg": "JPEG", "bmp": "BMP"}[name.rsplit(".", 1)[1]]
    options: dict[str, Any] = {} if dpi is None else {"dpi": (dpi, dpi)}
    image.save(path, kind, **options)
    return path


def images_of(board: Path) -> list[Any]:
    return list(parse(board.read_text()).root.find_all("image"))


async def test_scn_inv_pcb_019_create_move_delete(tools: Tools, empty: Path) -> None:
    png = picture(empty.parent, "a.png", (96, 48))  # 96 dpi when absent: 25.4 x 12.7 mm
    body = await tools.ok("set_board_reference_image", board=str(empty), image=str(png), x=10, y=20)
    # PNG stores whole pixels per metre, so 96 dpi is 96.012.
    assert body["size"] == {
        "width": pytest.approx(25.4, abs=0.01),
        "height": pytest.approx(12.7, abs=0.01),
    }
    assert body["position"] == {"x": 10, "y": 20}
    assert (body["layer"], body["scale"], body["opacity"]) == ("Dwgs.User", 1, 1)
    assert (body["source"], body["deleted"], body["locked"]) == ("file", False, False)
    uuid = body["uuid"]
    [node] = images_of(empty)
    # KiCad reads this PNG as 94 dpi, so the stored scale makes up the difference.
    assert node.value_of("layer") == "Dwgs.User"
    assert node.value_of("scale") == "0.979167"
    assert all(len(a.value) <= 76 for a in node.find("data").atoms())

    moved = await tools.ok(
        "set_board_reference_image",
        board=str(empty),
        uuid=uuid,
        x=0,
        y=0,
        reference_point="top_left",
        scale=2,
        layer="Cmts.User",
        locked=True,
    )
    assert moved["position"] == {
        "x": pytest.approx(25.4, abs=0.01),
        "y": pytest.approx(12.7, abs=0.01),
    }
    assert moved["size"] == {
        "width": pytest.approx(50.8, abs=0.02),
        "height": pytest.approx(25.4, abs=0.01),
    }
    assert (moved["layer"], moved["locked"]) == ("Cmts.User", True)
    [node] = images_of(empty)
    assert node.value_of("scale") == "1.95833"
    assert node.value_of("locked") == "yes"

    error = await tools.fail("set_board_reference_image", board=str(empty), uuid=uuid, x=1, y=1)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "locked_item")
    await tools.ok("set_board_reference_image", board=str(empty), uuid=uuid, locked=False)
    gone = await tools.ok("set_board_reference_image", board=str(empty), uuid=uuid, delete=True)
    assert gone["deleted"]
    assert gone["uuid"] == uuid
    assert images_of(empty) == []


async def test_formats_resolution_and_opacity(tools: Tools, tmp_path: Path) -> None:
    board = str(empty_board(tmp_path))
    for name, dpi, width in (("b.jpg", 300, 25.4), ("c.bmp", None, 79.375), ("d.png", 600, 12.7)):
        path = picture(tmp_path, name, (300, 150), dpi)
        body = await tools.ok(
            "set_board_reference_image",
            board=board,
            image=str(path),
            x=0,
            y=0,
            opacity=0.5,
        )
        assert body["size"]["width"] == pytest.approx(width, abs=0.01), name
        assert body["opacity"] == 0.5
    [*_, node] = images_of(Path(board))
    data = "".join(a.value for a in node.find("data").atoms())
    facts = picture_facts(base64.b64decode(data))
    assert facts["width"] * IMAGE.read(node)["scale"] == pytest.approx(12.7, abs=0.001)


@pytest.mark.parametrize(
    ("arguments", "kind", "reason"),
    [
        ({"x": 1, "y": 1}, "invalid_argument", "missing_image"),
        ({"image": "IMG", "x": 1}, "invalid_argument", "missing_y"),
        ({"uuid": "u", "delete": True, "x": 1}, "invalid_argument", "conflicting_fields"),
        ({"delete": True}, "invalid_argument", "missing_uuid"),
        ({"uuid": "u", "opacity": 0.5}, "invalid_argument", "opacity_needs_image"),
        ({"uuid": "00000000-0000-0000-0000-000000000000", "scale": 2}, "not_found", None),
        ({"image": "BAD", "x": 1, "y": 1}, "invalid_argument", "image_decode_failed"),
        ({"image": "BIG", "x": 1, "y": 1}, "invalid_argument", "image_too_large"),
        ({"image": "NONE", "x": 1, "y": 1}, "not_found", None),
        ({"image": "IMG", "x": 1, "y": 1, "layer": "In9.Cu"}, "invalid_argument", None),
    ],
)
async def test_refusals(
    tools: Tools, tmp_path: Path, arguments: dict[str, Any], kind: str, reason: str | None
) -> None:
    board = empty_board(tmp_path)
    before = board.read_bytes()
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"\x89PNG\r\n\x1a\nnot really")
    files = {
        "IMG": picture(tmp_path, "ok.png", (10, 10)),
        "BAD": bad,
        "BIG": picture(tmp_path, "big.png", (2100, 2100)),
        "NONE": tmp_path / "missing.png",
    }
    if "image" in arguments:
        arguments = {**arguments, "image": str(files[arguments["image"]])}
    error = await tools.fail("set_board_reference_image", board=str(board), **arguments)
    assert error["kind"] == kind, error
    if reason is not None:
        assert error["reason"] == reason
    assert board.read_bytes() == before


async def test_existing_images_stay_readable(tools: Tools, tmp_path: Path) -> None:
    """Other tools still see a board with an image as before."""
    board = str(empty_board(tmp_path))
    png = picture(tmp_path, "a.png", (20, 20))
    await tools.ok("set_board_reference_image", board=board, image=str(png), x=5, y=5)
    listed = await tools.ok("list_board_graphics", board=board)
    assert listed["count"] == 0
    found = await tools.ok("search_board", board=board, at={"x": 5, "y": 5})
    assert found is not None


@pytest.mark.kicad
async def test_written_images_load_in_kicad(kicad_tools: Tools, tmp_path: Path, major: int) -> None:
    board = empty_board(tmp_path, major)
    png = picture(tmp_path, "a.png", (120, 60), 300)
    made = await kicad_tools.ok(
        "set_board_reference_image", board=str(board), image=str(png), x=5, y=5, opacity=0.4
    )
    await kicad_tools.ok(
        "set_board_reference_image", board=str(board), uuid=made["uuid"], scale=3, locked=True
    )
    report, _ = await run_drc(kicad_tools.server.kicad.cli_runner(), board)
    assert report.violations is not None
    assert [IMAGE.read(n)["scale"] for n in images_of(board)] == [3]


async def _kicad_box(live_board: Path, uuid: str) -> tuple[float, float, float, float]:
    """KiCad's own bounding box of an item, mm: x, y, width, height."""
    ipc = KiCadIpc(resolve_endpoint(), latch=SeenLiveLatch())
    try:
        identity = await ipc.identify_board(live_board)
        assert identity.document is not None
        request = editor_commands_pb2.GetBoundingBox()
        request.header.document.CopyFrom(identity.document.specifier)
        request.items.add().value = uuid
        reply: Any = await ipc.read(
            lambda c: c.send(request, editor_commands_pb2.GetBoundingBoxResponse)
        )
    finally:
        await ipc.close()
    box = reply.boxes[0]
    return (
        box.position.x_nm / 1e6,
        box.position.y_nm / 1e6,
        box.size.x_nm / 1e6,
        box.size.y_nm / 1e6,
    )


@pytest.mark.kicad
@pytest.mark.parametrize("dpi", [254, None, 300])  # None: no resolution, so 96 (96.012 in PNG)
async def test_live_reference_image(
    live: Tools, live_board: Path, dpi: int | None, major: int
) -> None:
    board = str(live_board)
    png = picture(live_board.parent, "a.png", (960, 480), dpi)
    if major < 10:
        before = live_board.read_bytes()
        error = await live.fail(
            "set_board_reference_image", board=board, image=str(png), x=30, y=20, layer="F.Cu"
        )
        assert (error["kind"], error["capability"]) == (
            "unsupported_capability",
            "ipc_reference_image",
        )
        assert live_board.read_bytes() == before
        return
    made = await live.ok(
        "set_board_reference_image", board=board, image=str(png), x=30, y=20, layer="F.Cu"
    )
    assert made["source"] == "live"
    x, y, width, height = await _kicad_box(live_board, made["uuid"])
    print(dpi, made["size"], (x, y, width, height))  # noqa: T201
    # What OKM reports is what KiCad draws.
    assert width == pytest.approx(made["size"]["width"], abs=0.002)
    assert height == pytest.approx(made["size"]["height"], abs=0.002)
    assert x == pytest.approx(30 - width / 2, abs=0.002)
    moved = await live.ok(
        "set_board_reference_image", board=board, uuid=made["uuid"], x=0, y=0, scale=2
    )
    assert (moved["source"], moved["position"], moved["scale"]) == (
        "live",
        {"x": 0, "y": 0},
        2,
    )
    assert (await _kicad_box(live_board, made["uuid"]))[2] == pytest.approx(2 * width, abs=0.004)
    gone = await live.ok("set_board_reference_image", board=board, uuid=made["uuid"], delete=True)
    assert gone["deleted"]


async def test_scn_inv_pcb_019_spec_picture(tools: Tools, tmp_path: Path) -> None:
    board = empty_board(tmp_path)
    png = picture(tmp_path, "s.png", (200, 100), 100)
    body = await tools.ok(
        "set_board_reference_image", board=str(board), image=str(png), x=25, y=20, opacity=0.5
    )
    assert body["size"] == {
        "width": pytest.approx(50.8, abs=0.01),
        "height": pytest.approx(25.4, abs=0.01),
    }
    assert body["opacity"] == 0.5
    assert len(images_of(board)) == 1
    await tools.ok("set_board_reference_image", board=str(board), uuid=body["uuid"], delete=True)
    assert images_of(board) == []


@pytest.mark.parametrize(
    ("dpi", "kicad"), [(96, 94), (100, 99), (254, 254), (300, 300), (None, 300)]
)
def test_kicad_reads_whole_pixels_per_cm(tmp_path: Path, dpi: int | None, kicad: int) -> None:
    """Measured with GetBoundingBox on KiCad 10.0.6 for 96, 254 and 300 dpi."""
    path = picture(tmp_path, "k.png", (10, 10), dpi)
    with Image.open(path) as image:
        assert kicad_dpi(image) == kicad
