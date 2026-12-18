# SPDX-License-Identifier: Apache-2.0
"""measure_text: KiCad's answer when one runs, OKM's estimate otherwise (A-INV-PCB-11)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from google.protobuf.message import Message
from kipy.proto.common import ApiRequest
from kipy.proto.common.commands import base_commands_pb2
from kipy.proto.common.types import base_types_pb2

from open_kicad_mcp.kicad.text_extents import TextStyle, approximate
from tests.helpers import Tools
from tests.kicad.board_fakes import live_board
from tests.kicad.test_ipc import FakeKiCad

from .test_board_kicad import live
from .test_board_tools import _fresh_latch, tools

__all__ = ["_fresh_latch", "live", "live_board", "tools"]


@pytest.fixture(autouse=True)
def _no_kicad(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("KICAD_API_SOCKET", "OKM_IPC_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)


def test_estimate_follows_the_table() -> None:
    style = TextStyle(size=2, thickness=0.3)
    found = approximate("Ai .", style)
    # Advances A 18, i 10, space 16, . 10 (21sts), less the bearing 4.2, plus 3 strokes.
    assert (found.width, found.height) == (pytest.approx(5.642857), pytest.approx(3.393))
    assert (found.x, found.y) == (pytest.approx(-2.821429), pytest.approx(-1.6965))
    italic = approximate("Ai .", TextStyle(size=2, thickness=0.3, italic=True))
    assert italic.width == found.width  # KiCad's box ignores the slant
    two = approximate("Ai .\nA", style)
    assert two.width == found.width
    assert two.height == pytest.approx(3.393 + 1.609944 * 2)
    # Strokes thicker than a quarter of the size are drawn at a quarter.
    assert approximate("Ai .", TextStyle(size=2, thickness=0.9)) == approximate(
        "Ai .", TextStyle(size=2, thickness=0.5)
    )


async def test_scn_inv_pcb_020_estimate_without_kicad(tools: Tools) -> None:
    failed, body = await tools.raw("measure_text", text="AB", size=1)
    assert not failed, body
    assert (body["source"], body["approximate"]) == ("approximate", True)
    assert body["width"] == pytest.approx(2.107143)  # A 18 + B 21 (21sts) - 4.2 + 3 x 0.15
    assert body["height"] == pytest.approx(1.6965)
    assert body["bbox"] == {"x": -1.053571, "y": -0.84825, "width": 2.107143, "height": 1.6965}
    assert body["shapes"] == []
    assert any(w["code"] == "approximate" for w in body["warnings"]), body


@pytest.mark.parametrize(
    ("arguments", "kind", "detail"),
    [
        ({"include_shapes": True}, "kicad_unavailable", "outlines"),
        ({"allow_approximate": False}, "kicad_unavailable", "exact size"),
        ({"font": "DejaVu Sans"}, "unsupported_capability", "TrueType"),
    ],
)
async def test_what_needs_kicad(
    tools: Tools, arguments: dict[str, object], kind: str, detail: str
) -> None:
    error = await tools.fail("measure_text", text="A", **arguments)
    assert error["kind"] == kind
    assert detail in error["message"]
    if kind == "unsupported_capability":
        assert error["capability"] == "ipc_text_extents"


@pytest.fixture
def kicad(short_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeKiCad]:
    board = tmp_path / "b.kicad_pcb"
    board.write_text("x")
    server = FakeKiCad(short_dir / "s", board)
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", str(server.path))
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{server.path}")
    seen: list[base_commands_pb2.GetTextExtents] = []

    def extents(request: Message) -> Message:
        asked = base_commands_pb2.GetTextExtents()
        assert isinstance(request, ApiRequest)
        request.message.Unpack(asked)
        seen.append(asked)
        box = base_types_pb2.Box2()
        box.position.x_nm, box.position.y_nm = -1_000_000, -500_000
        box.size.x_nm, box.size.y_nm = 2_000_000, 1_000_000
        return box

    def shapes(_: Message) -> Message:
        reply = base_commands_pb2.GetTextAsShapesResponse()
        entry = reply.text_with_shapes.add()
        for (x1, y1), (x2, y2) in (((0, 0), (1, 0)), ((1, 0), (1, 1)), ((5, 5), (6, 6))):
            shape = entry.shapes.shapes.add()
            shape.attributes.stroke.width.value_nm = 150_000
            shape.segment.start.x_nm, shape.segment.start.y_nm = x1 * 1_000_000, y1 * 1_000_000
            shape.segment.end.x_nm, shape.segment.end.y_nm = x2 * 1_000_000, y2 * 1_000_000
        return reply

    server.handlers["GetTextExtents"] = extents
    server.handlers["GetTextAsShapes"] = shapes
    server.seen = seen  # type: ignore[attr-defined]
    yield server
    server.close()


async def test_live_answer_and_outlines(tools: Tools, kicad: FakeKiCad) -> None:
    body = await tools.ok("measure_text", text="Hi", size=1.5, italic=True, include_shapes=True)
    assert (body["source"], body["approximate"]) == ("live", False)
    assert body["bbox"] == {"x": -1.0, "y": -0.5, "width": 2.0, "height": 1.0}
    # Segments that meet are one stroke.
    assert body["shapes"] == [
        {"kind": "stroke", "points": [[0, 0], [1, 0], [1, 1]], "width": 0.15},
        {"kind": "stroke", "points": [[5, 5], [6, 6]], "width": 0.15},
    ]
    asked = kicad.seen[0]  # type: ignore[attr-defined]
    assert asked.text.text == "Hi"
    assert asked.text.attributes.size.x_nm == 1_500_000
    assert asked.text.attributes.stroke_width.value_nm == 225_000
    assert asked.text.attributes.italic


async def test_board_held_elsewhere_falls_back(tools: Tools, kicad: FakeKiCad) -> None:
    other = tools.root / "other.kicad_pcb"
    other.write_text("x")
    body = await tools.ok("measure_text", text="A", board=str(other))
    assert body["source"] == "approximate"
    error = await tools.fail("measure_text", text="A", board=str(other), allow_approximate=False)
    assert (error["kind"], error["reason"]) == ("kicad_unavailable", "board_not_open")


SAMPLES = ("Hello, World", "R12", "GND", "iiii", "WWWW", "x\ny", "The quick brown fox 0123456789")


@pytest.mark.kicad
async def test_kicad_agrees_with_the_estimate(live: Tools, live_board: Path) -> None:
    for text in SAMPLES:
        body = await live.ok("measure_text", text=text, size=1.5, board=str(live_board))
        assert body["source"] == "live", body
        guess = approximate(text, TextStyle(size=1.5, thickness=0.225))
        print(text.replace("\n", "|"), body["bbox"], guess)  # noqa: T201
        assert body["width"] == pytest.approx(guess.width, abs=0.001), text
        assert body["height"] == pytest.approx(guess.height, abs=0.001), text
    shaped = await live.ok("measure_text", text="AB", include_shapes=True)
    assert shaped["shapes"]
    assert all(s["kind"] == "stroke" for s in shaped["shapes"])
    xs = [p[0] for s in shaped["shapes"] for p in s["points"]]
    assert max(xs) - min(xs) <= shaped["width"] + 1e-6
