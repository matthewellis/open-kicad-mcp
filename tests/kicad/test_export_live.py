# SPDX-License-Identifier: Apache-2.0
"""Exports of a copy of the board open in KiCad, with a stand-in for kicad-cli: the copy's folder
never shows in files, results or errors, and the saved-file warning comes only when it should."""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.cli import CliProbe, CliRunner, Output
from open_kicad_mcp.kicad.export import export
from open_kicad_mcp.kicad.live_copy import CheckedBoard
from open_kicad_mcp.kicad.sexpr import parse
from open_kicad_mcp.tools.export_manufacturing.boards import SavedBoard
from open_kicad_mcp.tools.export_manufacturing.jobset_run import show_in_file
from open_kicad_mcp.tools.export_manufacturing.models import models_leave_project

from .test_cli import fake_cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake CLI is a script")

#: Writes the board it read into its output, as GenCAD does, and says it on both streams.
NAMES_INPUT = """
target, board = args[args.index('--output') + 1], args[-1]
print('Loading', board)
if 'fail' in board:
    print('cannot load', board, file=sys.stderr)
    sys.exit(2)
open(target, 'w').write('DRAWING "' + board + '"\\n' + open(board).read())
"""


@pytest.fixture(autouse=True)
def probed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(*_: object) -> None:
        return None

    async def version(_: object) -> str:
        return "10.0.6"

    monkeypatch.setattr(CliProbe, "require", nothing)
    monkeypatch.setattr(CliProbe, "version", version)


def boards(tmp_path: Path, name: str = "b.kicad_pcb") -> tuple[Path, Path]:
    user = tmp_path / "project" / name
    copy = tmp_path / "okm-live-x" / "board" / name
    for path, text in ((user, "(kicad_pcb saved)"), (copy, "(kicad_pcb live)")):
        path.parent.mkdir(parents=True)
        path.write_text(text)
    return user, copy


async def test_a_copy_is_exported_under_the_users_name(tmp_path: Path) -> None:
    user, copy = boards(tmp_path)
    checked = CheckedBoard(copy, user, "live_copy")
    runner = CliRunner(fake_cli(tmp_path, NAMES_INPUT))
    (user.parent / f"~{user.name}.lck").write_text("")  # KiCad has it open, and it was copied
    target = tmp_path / "out" / "b.cad"
    done = await export(runner, "pcb export gencad", user, Output("b.cad", target), checked=checked)
    assert target.read_text() == f'DRAWING "{user}"\n(kicad_pcb live)'
    assert done.checked_source == "live_copy"
    assert done.source["path"] == str(user)
    assert done.warnings == ()
    assert str(copy.parent) not in done.log
    assert str(user) in done.log
    assert str(user) in done.kicad_cli["argv"]
    assert all("okm-live-" not in arg for arg in done.kicad_cli["argv"])

    memory = await export(runner, "pcb export gencad", user, Output("b.cad"), checked=checked)
    assert memory.contents["b.cad"].startswith(f'DRAWING "{user}"'.encode())
    assert memory.files == ()


async def test_errors_name_the_users_board(tmp_path: Path) -> None:
    user, copy = boards(tmp_path, "fail.kicad_pcb")
    runner = CliRunner(fake_cli(tmp_path, NAMES_INPUT))
    with pytest.raises(OkmError) as caught:
        await export(
            runner,
            "pcb export gencad",
            user,
            Output("b.cad", tmp_path / "out.cad"),
            checked=CheckedBoard(copy, user, "live_copy"),
        )
    assert str(user) in caught.value.fields["stderr_tail"]
    assert "okm-live-" not in str(caught.value.to_dict())
    assert not (tmp_path / "out.cad").exists()


async def test_the_saved_file_warns_only_when_kicad_may_hold_more(tmp_path: Path) -> None:
    user, _ = boards(tmp_path)
    runner = CliRunner(fake_cli(tmp_path, NAMES_INPUT))
    target = Output("b.cad", tmp_path / "out.cad")

    quiet = CheckedBoard(user, user, "saved_file")
    done = await export(runner, "pcb export gencad", user, target, checked=quiet)
    assert (done.checked_source, done.warnings) == ("saved_file", ())

    why = "KiCad has this board open, and the file does not hold exactly what KiCad shows."
    differs = CheckedBoard(user, user, "saved_file", why)
    done = await export(runner, "pcb export gencad", user, target, checked=differs)
    (warning,) = done.warnings
    assert warning["code"] == "open_in_kicad"
    assert why in warning["message"]

    (user.parent / f"~{user.name}.lck").write_text("")
    done = await export(runner, "pcb export gencad", user, target, checked=quiet)
    assert [w["code"] for w in done.warnings] == ["open_in_kicad"]
    # A schematic, which has no copy, keeps the lock-file rule.
    done = await export(runner, "pcb export gencad", user, target)
    assert done.checked_source is None
    assert [w["code"] for w in done.warnings] == ["open_in_kicad"]


def test_jobset_outputs_lose_the_copys_folder(tmp_path: Path) -> None:
    user, copy = boards(tmp_path)
    checked = CheckedBoard(copy, user, "live_copy")
    plain = tmp_path / "b.cad"
    plain.write_text(f'DRAWING "{copy}"')
    show_in_file(plain, checked)
    assert plain.read_text() == f'DRAWING "{user}"'
    archive = tmp_path / "fab.zip"
    with zipfile.ZipFile(archive, "w") as made:
        made.writestr("b.cad", f'DRAWING "{copy}"')
        made.writestr("b.drl", "M48")
    show_in_file(archive, checked)
    with zipfile.ZipFile(archive) as read:
        assert read.read("b.cad").decode() == f'DRAWING "{user}"'
        assert read.read("b.drl") == b"M48"
    untouched = tmp_path / "other.zip"
    with zipfile.ZipFile(untouched, "w") as made:
        made.writestr("b.drl", "M48")
    before = untouched.read_bytes()
    show_in_file(untouched, checked)
    assert untouched.read_bytes() == before


def test_models_above_the_project_keep_the_saved_board(tmp_path: Path) -> None:
    def board(*uris: str) -> SavedBoard:
        models = " ".join(f'(footprint "x" (model "{uri}"))' for uri in uris)
        return SavedBoard(tmp_path / "b.kicad_pcb", parse(f"(kicad_pcb {models})".encode()).root)

    inside = ("${KIPRJMOD}/m/a.step", "${KISYS3DMOD}/a.step", "/abs/a.step", "m/a.step")
    assert not models_leave_project(board(*inside))
    for above in ("${KIPRJMOD}/../a.step", "../a.step", "./../a.step", "$(KIPRJMOD)\\\\..\\\\a"):
        assert models_leave_project(board(*inside, above)), above
