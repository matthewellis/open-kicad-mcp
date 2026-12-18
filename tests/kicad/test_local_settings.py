# SPDX-License-Identifier: Apache-2.0
"""kicad-cli 10 rewrites the .kicad_prl of what it loads. The runner must undo that."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.cli import CliRunner, Output
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.fixtures.generator import write_divider_project

from .test_cli import fake_cli

posix = pytest.mark.skipif(sys.platform == "win32", reason="the fake CLI is a script")
WRITES = "open(args[0].replace('kicad_sch', 'kicad_prl'), 'w').write('changed')\n"


def _project(tmp_path: Path, prl: str | None) -> tuple[Path, Path]:
    folder = tmp_path / "p"
    folder.mkdir()
    schematic, settings = folder / "a.kicad_sch", folder / "a.kicad_prl"
    schematic.write_text("()")
    if prl is not None:
        settings.write_text(prl)
        os.utime(settings, ns=(10**18, 10**18))
    return schematic, settings


def _is_original(settings: Path, prl: str | None) -> bool:
    if prl is None:
        return not settings.exists()
    return settings.read_text() == prl and settings.stat().st_mtime_ns == 10**18


def _tree(folder: Path) -> dict[str, tuple[bytes, int]]:
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir() if p.is_file()}


@posix
@pytest.mark.parametrize("prl", [None, "mine"])
@pytest.mark.parametrize("end", ["", "sys.exit(3)", "time.sleep(60)"])
async def test_restored_after_success_failure_and_timeout(
    tmp_path: Path, prl: str | None, end: str
) -> None:
    schematic, settings = _project(tmp_path, prl)
    runner = CliRunner(fake_cli(tmp_path, WRITES + end), timeout_s=1.5 if "sleep" in end else 30)
    if end:
        with pytest.raises(OkmError):
            await runner.run([schematic])
    else:
        assert (await runner.run([schematic])).warnings == ()
    assert _is_original(settings, prl)
    assert len(list(schematic.parent.iterdir())) == (1 if prl is None else 2)


@posix
async def test_restored_after_a_run_on_the_project_file(tmp_path: Path) -> None:
    """``jobset run`` takes the project, and KiCad 10 rewrites its settings as well."""
    schematic, settings = _project(tmp_path, "mine")
    project = schematic.with_suffix(".kicad_pro")
    project.write_text("{}")
    writes = "open(args[0].replace('kicad_pro', 'kicad_prl'), 'w').write('changed')\nsys.exit(6)"
    result = await CliRunner(fake_cli(tmp_path, writes)).run([project], check=False)
    assert result.exit_code == 6
    assert result.warnings == ()
    assert _is_original(settings, "mine")


@posix
async def test_restored_after_cancellation(tmp_path: Path) -> None:
    schematic, settings = _project(tmp_path, "mine")
    runner = CliRunner(fake_cli(tmp_path, WRITES + "time.sleep(60)"))
    task = asyncio.create_task(runner.run([schematic]))
    while settings.read_text() != "changed":
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _is_original(settings, "mine")


@posix
async def test_runs_on_one_project_do_not_overlap(tmp_path: Path) -> None:
    schematic, settings = _project(tmp_path, None)
    body = f"assert not os.path.exists({str(settings)!r})\n{WRITES}time.sleep(0.1)"
    cli = fake_cli(tmp_path, body)
    # Two runners, because the server and the tests make their own.
    runs = [CliRunner(cli).run([schematic]) for _ in range(3)]
    await asyncio.gather(*runs)
    assert not settings.exists()


@posix
async def test_left_alone_while_kicad_has_the_project_open(tmp_path: Path) -> None:
    schematic, settings = _project(tmp_path, "mine")
    (schematic.parent / "~a.kicad_pro.lck").write_text("{}")
    await CliRunner(fake_cli(tmp_path, WRITES)).run([schematic])
    assert settings.read_text() == "changed"


@posix
async def test_left_alone_when_kicad_opens_the_project_during_the_run(tmp_path: Path) -> None:
    schematic, settings = _project(tmp_path, "mine")
    lock = schematic.parent / "~a.kicad_pro.lck"
    await CliRunner(fake_cli(tmp_path, f"{WRITES}open({str(lock)!r}, 'w')")).run([schematic])
    assert settings.read_text() == "changed"


@posix
async def test_failed_restore_is_a_warning(tmp_path: Path) -> None:
    schematic, settings = _project(tmp_path, "mine")
    lock_folder = (
        f"{WRITES}os.chmod({str(settings)!r}, 0o444); os.chmod({str(schematic.parent)!r}, 0o555)"
    )
    try:
        result = await CliRunner(fake_cli(tmp_path, lock_folder)).run([schematic])
    finally:
        schematic.parent.chmod(0o755)
    assert [w["code"] for w in result.warnings] == ["local_settings_not_restored"]


@pytest.mark.kicad
@pytest.mark.parametrize("state", ["absent", "present", "read-only folder"])
@pytest.mark.parametrize(
    "command", ["sch erc", "sch export svg", "sch export netlist", "pcb drc", "board alone"]
)
async def test_kicad_leaves_the_project_unchanged(
    kicad_install: SandboxInstall, tmp_path: Path, command: str, state: str
) -> None:
    """On 10.0.6 each command here creates the file when it is absent, and rewrites this one."""
    major = int(kicad_install.version.split(".")[0])
    project = write_divider_project(tmp_path / "p", major=major)
    source = project.board if not command.startswith("sch") else project.schematic
    if command == "board alone":
        command, source = "pcb drc", project.board.rename(project.folder / "other.kicad_pcb")
    settings = source.with_suffix(".kicad_prl")
    if state != "absent":
        settings.write_text('{"meta": {"version": 3}}')
        os.utime(settings, ns=(10**18, 10**18))
    before = _tree(project.folder)
    if state == "read-only folder":
        project.folder.chmod(0o555)
    runner = CliRunner(kicad_install.cli, env=private_env(tmp_path / "env"), timeout_s=90)
    kind = "directory" if command.endswith("svg") else "file"
    try:
        result = await runner.run([*command.split(), "-o", Output("out", kind=kind), source])
    finally:
        project.folder.chmod(0o755)
    after = _tree(project.folder)
    assert after == before
    assert result.warnings == ()
