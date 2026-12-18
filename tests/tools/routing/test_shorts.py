# SPDX-License-Identifier: Apache-2.0
"""The refusals, judged by KiCad: what was refused shorts two nets, what was accepted does not.

Every path starts on a pad of its own net. KiCad gives loose copper the net of whatever it touches,
so its DRC sees a short only between copper that is held on two nets.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board import contact, read_board
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.helpers import Tools
from tests.kicad.board_fakes import context

from .boards import f_r2
from .kicad import shorts
from .test_tracks import at, pad

Call = tuple[str, dict[str, Any]]
TRACK = {"layer": "F.Cu", "width": 0.25}
VIA = {"diameter": 0.8, "drill": 0.4}


def line(net: str, start: tuple[float, float], end: tuple[float, float], **more: Any) -> Call:
    return "route_trace", {"net": net, "start": at(*start), "end": at(*end), **TRACK, **more}


def pads(a: dict[str, str], b: dict[str, str], **more: Any) -> Call:
    return "route_pad_to_pad", {"from": a, "to": b, **more}


#: Each shorts two nets of F-R2 unless it is refused.
SHORT: list[Call] = [
    # C1.1 (+3V3) across C1.2 (GND)
    line("+3V3", (26.225, 24), (30, 24)),
    # R1.2 (GND) to the rim of R2.1 (N1): 5 µm into the pad
    line("GND", (10.775, 30), (12.705, 30)),
    # J2.2 (D_N) over the round pad J2.3 (E1), 5 µm into it
    line("D_N", (42, 3), (44, 2.38)),
    # A via on R1.1 (N1) that reaches R1.2 (GND)
    ("add_via", {"net": "N1", "position": at(9.98, 30), **VIA}),
    (
        "route_arc_trace",
        {
            "net": "GND",
            "start": at(27.775, 24),
            "mid": at(27, 23),
            "end": at(26.225, 23.7),
            **TRACK,
        },
    ),
    (
        "route_differential_pair",
        {
            "positive_net": "D_P",
            "negative_net": "D_N",
            "start": at(41.8, 3),
            "end": at(41.8, 8),
            "width": 1.5,
            "gap": 0.5,
            "layer": "F.Cu",
        },
    ),
    pads(pad("C1", "1"), pad("U1", "8"), path_style="direct"),
]
#: Each comes close to another net, or crosses it on another layer.
CLEAR: list[Call] = [
    line("+3V3", (26.225, 24), (26.225, 30)),
    # 5 µm short of R2.1
    line("GND", (10.775, 30), (12.695, 30)),
    line("+3V3", (2, 20), (2, 10), layer="B.Cu"),
    ("add_via", {"net": "N1", "position": at(9.225, 30), **VIA}),
    (
        "route_arc_trace",
        {"net": "GND", "start": at(27.775, 24), "mid": at(29, 27), "end": at(27.775, 30), **TRACK},
    ),
    pads(pad("J1", "1"), pad("R2", "2"), path_style="direct", width=0.25),
    line("N1", (13.225, 30), (13.225, 36)),
]


async def content(board: Path, folder: Path) -> Path:
    """The board as it is now, in KiCad or on disk, in a file for DRC."""
    read = await read_board(context(board.parent), str(board))
    folder.mkdir(parents=True, exist_ok=True)
    copy = folder / "copy.kicad_pcb"
    copy.write_bytes(read.board.document.to_bytes())
    shutil.copy(board.with_suffix(".kicad_pro"), copy.with_suffix(".kicad_pro"))
    return copy


async def check_refused(install: SandboxInstall, board: Path, call: Call, work: Path) -> None:
    tools, (name, args) = Tools(board.parent), call
    error = await tools.fail(name, board=str(board), **args)
    assert error["reason"] == "other_net_contact"
    assert not await shorts(install, await content(board, work / "before"), work / "drc0")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(contact, "contacts", lambda *_: [])
        await tools.ok(name, board=str(board), **args)
    assert await shorts(install, await content(board, work / "after"), work / "drc1")


async def check_accepted(install: SandboxInstall, board: Path, work: Path) -> None:
    tools = Tools(board.parent)
    for name, args in CLEAR:
        await tools.ok(name, board=str(board), **args)
    assert not await shorts(install, await content(board, work / "after"), work / "drc")


def ident(call: Call) -> str:
    return f"{call[0]}{SHORT.index(call)}"


@pytest.mark.kicad
@pytest.mark.parametrize("call", SHORT, ids=ident)
async def test_refused_in_file(call: Call, kicad_install: SandboxInstall, tmp_path: Path) -> None:
    board = f_r2(int(kicad_install.version.split(".")[0])).write(tmp_path)
    await check_refused(kicad_install, board, call, tmp_path)


@pytest.mark.kicad
@pytest.mark.parametrize("call", SHORT, ids=ident)
async def test_refused_live(
    call: Call, kicad_install: SandboxInstall, live_r2: Path, tmp_path: Path
) -> None:
    await check_refused(kicad_install, live_r2, call, tmp_path)


@pytest.mark.kicad
async def test_accepted_in_file(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    board = f_r2(int(kicad_install.version.split(".")[0])).write(tmp_path)
    await check_accepted(kicad_install, board, tmp_path)


@pytest.mark.kicad
async def test_accepted_live(kicad_install: SandboxInstall, live_r2: Path, tmp_path: Path) -> None:
    await check_accepted(kicad_install, live_r2, tmp_path)
