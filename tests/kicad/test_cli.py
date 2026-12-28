# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import embedded_files, process
from open_kicad_mcp.kicad.cli import (
    CliProbe,
    CliRunner,
    Output,
    erc_coordinate_status,
    output_kind,
    parse_drc_report,
    parse_erc_report,
    parse_help,
    run_drc,
    run_erc,
)
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import parse

from ..conftest import EMPTY_BOARD

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake CLI is a script")


def fake_cli(tmp_path: Path, body: str) -> str:
    path = tmp_path / "fake-cli"
    path.write_text(f"#!{sys.executable}\nimport os, subprocess, sys, time\nargs = sys.argv[1:]\n")
    with path.open("a") as handle:
        handle.write(body)
    path.chmod(0o755)
    return str(path)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _read_pids(path: Path) -> list[int]:
    for _ in range(200):
        if path.exists() and len(pids := path.read_text().split()) == 2:
            return [int(p) for p in pids]
        await asyncio.sleep(0.05)
    raise AssertionError("the fake CLI did not start")


async def test_nonzero_exit_with_output_is_success_with_warning(tmp_path: Path) -> None:
    body = "open(args[1], 'w').write('data'); print('deprecated', file=sys.stderr); sys.exit(3)"
    target = tmp_path / "final" / "a.txt"
    result = await CliRunner(fake_cli(tmp_path, body)).run(["-o", Output("a.txt", target)])
    assert target.read_text() == "data"
    assert result.files == (Path(os.path.realpath(target)),)
    assert result.warnings[0]["code"] == "kicad_cli_nonzero_exit"
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("write", ["pass", "open(args[0], 'w').close()"])
async def test_missing_or_empty_output_fails_and_keeps_old_file(tmp_path: Path, write: str) -> None:
    target = tmp_path / "a.txt"
    target.write_text("old")
    cli = fake_cli(tmp_path, f"{write}\nprint('x' * 9000 + 'END', file=sys.stderr)")
    with pytest.raises(OkmError) as caught:
        await CliRunner(cli).run([Output("a.txt", target)])
    assert caught.value.kind is ErrorKind.EXTERNAL_TOOL_FAILED
    assert caught.value.fields["exit_code"] == 0
    tail = caught.value.fields["stderr_tail"]
    assert len(tail) == 4096
    assert tail.endswith("END\n")
    assert target.read_text() == "old"


async def test_directory_output_reports_only_new_files(tmp_path: Path) -> None:
    target = tmp_path / "out"
    target.mkdir()
    (target / "stale.gbr").write_text("old")
    body = "open(os.path.join(args[0], 'new.gbr'), 'w').write('x')"
    runner = CliRunner(fake_cli(tmp_path, body))
    result = await runner.run([Output("g", target, "directory")])
    assert [p.name for p in result.files] == ["new.gbr"]
    with pytest.raises(OkmError) as caught:
        await runner.run([Output("g", target, "directory")], overwrite=False)
    assert caught.value.kind is ErrorKind.CONFLICT


async def test_the_caller_can_judge_the_exit_code(tmp_path: Path) -> None:
    runner = CliRunner(fake_cli(tmp_path, "print('half done'); sys.exit(6)"))
    result = await runner.run(["x"], check=False)
    assert (result.exit_code, result.stdout.strip()) == (6, "half done")
    with pytest.raises(OkmError):
        await runner.run(["x"])


async def test_arguments_never_reach_a_shell(tmp_path: Path) -> None:
    cli = fake_cli(tmp_path, "print(args[0]); print(os.getcwd())")
    hostile = "$(touch pwned); `id` && echo"
    result = await CliRunner(cli).run([hostile])
    echoed, cwd = result.stdout.splitlines()
    assert echoed == hostile
    assert cwd != str(Path.cwd())
    assert not Path(cwd).exists()


SLEEPER = """
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
open(args[0], 'w').write('partial')
open(args[1], 'w').write(f'{os.getpid()} {child.pid}')
time.sleep(60)
"""


async def test_timeout_kills_the_process_tree(tmp_path: Path) -> None:
    pids = tmp_path / "pids"
    target = tmp_path / "report"
    runner = CliRunner(fake_cli(tmp_path, SLEEPER), timeout_s=1.5)
    with pytest.raises(OkmError) as caught:
        await runner.run([Output("r", target), str(pids)])
    assert caught.value.reason == "timeout"
    await asyncio.sleep(0.2)
    assert not any(_alive(p) for p in await _read_pids(pids))
    assert not target.exists()


async def test_scn_x_011_cancellation(tmp_path: Path) -> None:
    pids = tmp_path / "pids"
    target = tmp_path / "report"
    runner = CliRunner(fake_cli(tmp_path, SLEEPER), concurrency=1)
    task = asyncio.create_task(runner.run([Output("r", target), str(pids)]))
    started = await _read_pids(pids)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.2)
    assert not any(_alive(p) for p in started)
    assert not target.exists()
    # The slot is free again, so the next call works.
    ok = CliRunner.run(runner, ["/dev/null", "/dev/null"], timeout_s=0.3)
    with pytest.raises(OkmError, match="did not finish"):
        await ok


@pytest.fixture
def unkillable(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[subprocess.Popen[bytes]]]:
    """Ordinary children that look stuck: killing them does nothing and they never end."""
    started: list[subprocess.Popen[bytes]] = []

    class Stuck(subprocess.Popen[bytes]):
        def __init__(self, *args: Any, **options: Any) -> None:
            super().__init__(*args, **options)
            started.append(self)

        def poll(self) -> int | None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            assert timeout is not None, "this would wait for ever"
            time.sleep(timeout)
            raise subprocess.TimeoutExpired(self.args, timeout)

        def kill(self) -> None:
            pass

    killpg = os.killpg
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", Stuck)
        patch.setattr(os, "killpg", lambda pid, number: None)  # pyright: ignore
        patch.setattr(process, "KILL_WAIT_S", 0.3)
        yield started
    for child in started:
        killpg(child.pid, signal.SIGKILL)
        subprocess.Popen.wait(child, 10)


STUCK = "if args[0] != 'quick': time.sleep(60)"


async def test_a_process_that_cannot_be_killed_is_given_up(
    tmp_path: Path,
    unkillable: list[subprocess.Popen[bytes]],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(process, "KILL_WAIT_S", 2.0)
    runner = CliRunner(fake_cli(tmp_path, STUCK), timeout_s=0.3, concurrency=1)
    ticks = [time.monotonic()]

    async def tick() -> None:
        while True:
            await asyncio.sleep(0.02)
            ticks.append(time.monotonic())

    ticking = asyncio.create_task(tick())
    with pytest.raises(OkmError) as caught:
        await runner.run(["secret-argument"])
    ticking.cancel()
    pid = unkillable[0].pid
    assert caught.value.reason == "timeout"
    assert caught.value.fields["stuck_pid"] == pid
    assert str(pid) in caught.value.message
    assert "restart of the computer" in caught.value.message
    assert f"process {pid} (fake-cli)" in caplog.text
    assert "secret-argument" not in caplog.text
    longest_pause = max(b - a for a, b in pairwise(ticks))
    assert longest_pause < 1.5, "the server must go on while it waits"
    with pytest.raises(OkmError, match="cannot be killed"):  # the slot is free again
        await asyncio.wait_for(runner.run(["again"]), 10)


async def test_cancelling_a_process_that_cannot_be_killed(
    tmp_path: Path, unkillable: list[subprocess.Popen[bytes]]
) -> None:
    runner = CliRunner(fake_cli(tmp_path, STUCK), concurrency=1)
    for _ in range(2):
        task = asyncio.create_task(runner.run(["wait"]))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 10)
    assert len(unkillable) == 2


async def test_a_temporary_folder_that_cannot_be_removed_is_no_second_error(
    tmp_path: Path,
    unkillable: list[subprocess.Popen[bytes]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(path: Any, **_: Any) -> None:
        raise PermissionError(f"{path} is in use")

    runner = CliRunner(fake_cli(tmp_path, STUCK), timeout_s=0.3)
    monkeypatch.setattr(os, "rmdir", refuse)
    with pytest.raises(OkmError) as caught:
        await runner.run(["wait"])
    assert caught.value.reason == "timeout"


def test_a_short_command_that_cannot_be_killed_gives_nothing(
    tmp_path: Path, unkillable: list[subprocess.Popen[bytes]]
) -> None:
    command = [fake_cli(tmp_path, STUCK), "wait"]
    assert process.program_output(command, env=os.environ, timeout_s=0.1) is None
    assert len(unkillable) == 1


def test_the_interpreter_ends_while_a_given_up_child_still_runs(tmp_path: Path) -> None:
    script = f"""
import asyncio, os, subprocess
from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad import cli, process
process.KILL_WAIT_S = 0.2
os.killpg = lambda *_: None
subprocess.Popen.kill = lambda self: None
try:
    asyncio.run(cli.CliRunner({fake_cli(tmp_path, "time.sleep(30)")!r}, timeout_s=0.3).run(["x"]))
except OkmError as exc:
    print(exc.fields["stuck_pid"])
"""
    started = time.monotonic()
    out = subprocess.run(
        [sys.executable, "-c", script], stdout=subprocess.PIPE, timeout=60, check=False
    )
    assert int(out.stdout) > 0
    assert time.monotonic() - started < 25


async def test_concurrency_is_bounded(tmp_path: Path) -> None:
    cli = fake_cli(tmp_path, "s = time.time(); time.sleep(0.3); print(s, time.time())")
    runner = CliRunner(cli, concurrency=2)
    runs = await asyncio.gather(*(runner.run([]) for _ in range(5)))
    spans = [tuple(map(float, r.stdout.split())) for r in runs]
    assert max(sum(a <= s < b for a, b in spans) for s, _ in spans) == 2


async def test_missing_executable(tmp_path: Path) -> None:
    with pytest.raises(OkmError) as caught:
        await CliRunner(tmp_path / "none").run(["version"])
    assert caught.value.reason == "kicad_cli_not_found"


async def test_a_configuration_without_tables_gets_the_template_ones(tmp_path: Path) -> None:
    """kicad-cli sees the stock libraries the library tools see, from a private copy (A-LIB-01)."""
    install = tmp_path / "kicad"
    (install / "bin").mkdir(parents=True)
    template = install / "share/kicad/template"
    template.mkdir(parents=True)
    (template / "fp-lib-table").write_text("(fp_lib_table)")
    (template / "sym-lib-table").write_text("(sym_lib_table)")
    env = private_env(tmp_path / "private")
    config = Path(env["KICAD_CONFIG_HOME"]) / "10.0"
    config.mkdir(parents=True)
    (config / "kicad_common.json").write_text("{}")
    (config / "sym-lib-table").write_text("(sym_lib_table (lib (name own)))")
    cli = fake_cli(
        install / "bin",
        "if args == ['version']:\n    print('10.0.6')\nelse:\n"
        "    home = os.environ['KICAD_CONFIG_HOME']\n"
        "    print(home, *sorted(os.listdir(os.path.join(home, '10.0'))))\n",
    )
    (install / "bin/fake-cli").rename(install / "bin/kicad-cli")
    cli = cli.replace("fake-cli", "kicad-cli")
    board = tmp_path / "b.kicad_pcb"
    board.write_text(EMPTY_BOARD, "utf-8")

    result = await CliRunner(cli, env=env).run(["pcb", "drc", board])
    home, *files = result.stdout.split()
    assert home != env["KICAD_CONFIG_HOME"]
    assert files == ["fp-lib-table", "kicad_common.json", "sym-lib-table"]
    assert not Path(home).exists()  # the copy lives only for the run
    assert not (config / "fp-lib-table").exists()  # the configuration is never written
    assert "own" in (config / "sym-lib-table").read_text()

    (config / "fp-lib-table").write_text("(fp_lib_table)")
    result = await CliRunner(cli, env=env).run(["pcb", "drc", board])
    assert result.stdout.split()[0] == env["KICAD_CONFIG_HOME"]


HELP = """Usage: export svg [--help] [--output OUTPUT_DIR] INPUT_FILE

Optional arguments:
  -h, --help     Shows help message and exits
  -o, --output   Output directory, see --not-a-flag
                 --also-not-a-flag
  --mode-single  One file
"""


def test_parse_help() -> None:
    parsed = parse_help(HELP)
    assert parsed.flags == {"-h", "--help", "-o", "--output", "--mode-single"}
    assert not parsed.subcommands


GENCAD_FLAGS = {
    *("-h", "--help", "-o", "--output", "-D", "--define-var", "-f", "--flip-bottom-pads"),
    *("--unique-pins", "--unique-footprints", "--use-drill-origin", "--store-origin-coord"),
}


@pytest.mark.parametrize("version", ["9.0.6", "10.0.6"])
def test_parse_help_accepts_options_indented_by_three_spaces(version: str) -> None:
    text = (Path(__file__).parent / f"data/gencad-help-{version}.txt").read_text("utf-8")
    assert parse_help(text).flags == GENCAD_FLAGS
    wrapped = text.replace("Use in the format of", "--not-a-flag in the format of")
    assert "--not-a-flag" in wrapped
    assert parse_help(wrapped).flags == GENCAD_FLAGS


async def test_probe_walks_parents_caches_and_is_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KICAD_CONFIG_HOME", "/user/config")
    log = tmp_path / "log"
    body = f"""
open({str(log)!r}, 'a').write(' '.join(args) + '|' + os.environ['KICAD_CONFIG_HOME'] + chr(10))
tree = {{'': 'pcb', 'pcb': 'drc'}}
key = ' '.join(a for a in args if a != '--help')
if args == ['version']: print('10.0.6')
elif key == 'pcb drc': print('Optional arguments:\\n  --refill-zones  x')
else: print('Subcommands:\\n  ' + tree.get(key, 'pcb') + '   text')
"""
    cli = fake_cli(tmp_path, body)
    probe = CliProbe(cli)
    assert await probe.has_subcommand("pcb drc")
    assert not await probe.has_subcommand("pcb hpgl")
    assert await probe.has_flag("pcb drc", "--refill-zones")
    assert await probe.major() == 10
    lines = log.read_text().splitlines()
    assert await CliProbe(cli).has_flag("pcb drc", "--refill-zones")
    assert log.read_text().splitlines() == lines
    assert len(lines) == 4
    assert not any("/user/config" in line for line in lines)
    os.utime(cli, ns=(1, 1))
    assert await CliProbe(cli).major() == 10
    assert len(log.read_text().splitlines()) == 5
    with pytest.raises(OkmError) as caught:
        await probe.require("pcb drc", "--new")
    assert caught.value.kind is ErrorKind.UNSUPPORTED_CAPABILITY


@pytest.mark.parametrize(
    ("version", "status", "scale"),
    [
        ("9.0.6", "corrected", 100),
        ("10.0.6", "corrected", 100),
        ("10.0.7", "verbatim", 1),
        ("11.0.0", "verbatim", 1),
        ("10.99.0", "withheld", None),
        ("10.0.6-rc1", "withheld", None),
        (None, "withheld", None),
    ],
)
def test_erc_coordinate_status(version: str | None, status: str, scale: int | None) -> None:
    result = erc_coordinate_status(version)
    assert (result.status, result.scale_applied) == (status, scale)


def _violation(**extra: Any) -> dict[str, Any]:
    item = {"description": "Pin at 0.3 mm", "uuid": "u", "pos": {"x": 0.3175, "y": 0.3048}}
    return {"type": "t", "severity": "error", "description": "d", "items": [item], **extra}


def test_erc_report_positions_are_corrected() -> None:
    sheet = {"path": "/", "uuid_path": "/u", "violations": [_violation(excluded=True)]}
    report = parse_erc_report(json.dumps({"kicad_version": "10.0.6", "sheets": [sheet]}))
    found = report.violations[0]
    assert found.pos
    assert (found.pos.x, found.pos.y) == (31.75, 30.48)
    assert found.kicad_reported_pos
    assert found.kicad_reported_pos.x == 0.3175
    assert found.excluded
    assert found.sheet_path == "/"
    assert found.items[0].description == "Pin at 0.3 mm"
    withheld = parse_erc_report(json.dumps({"sheets": [sheet]})).violations[0]
    assert withheld.pos is None
    assert withheld.kicad_reported_pos


def test_drc_report_is_not_scaled_and_absent_sections_are_none() -> None:
    report = parse_drc_report(json.dumps({"kicad_version": "9.0.6", "violations": [_violation()]}))
    assert report.violations
    assert report.violations[0].pos
    assert report.violations[0].pos.x == 0.3175
    assert report.unconnected_items is None
    assert report.schematic_parity is None


@pytest.mark.parametrize("data", ["", "[]", "{}", '{"violations": [{}]}', '{"violations": 3}'])
def test_bad_reports(data: str) -> None:
    for reader in (parse_drc_report, parse_erc_report):
        with pytest.raises(OkmError) as caught:
            reader(data)
        assert caught.value.reason == "unrecognised_report"


# --- Real kicad-cli ------------------------------------------------------------------------


@pytest.fixture
def real_runner(kicad_install: SandboxInstall, tmp_path: Path) -> CliRunner:
    env = private_env(tmp_path / "private")
    return CliRunner(kicad_install.cli, env=env, timeout_s=60, concurrency=1)


@pytest.mark.kicad
async def test_real_probe(kicad_install: SandboxInstall) -> None:
    probe = CliProbe(kicad_install.cli)
    started = time.monotonic()
    assert await probe.version() == kicad_install.version
    ten = await probe.major() >= 10
    assert await probe.has_flag("pcb drc", "--refill-zones") is ten
    assert await probe.has_subcommand("pcb export gerber") is not ten
    assert await probe.has_subcommand("pcb import") is ten
    assert time.monotonic() - started < 30


@pytest.mark.kicad
async def test_real_drc_and_erc(real_runner: CliRunner, tmp_path: Path) -> None:
    board = tmp_path / "b.kicad_pcb"
    board.write_text(EMPTY_BOARD, "utf-8")
    report, _ = await run_drc(real_runner, board, publish_to=tmp_path / "drc.json")
    assert report.violations
    assert report.schematic_parity is None
    assert "invalid_outline" in {v.rule for v in report.violations}
    assert (tmp_path / "drc.json").stat().st_size

    schematic = tmp_path / "s.kicad_sch"
    schematic.write_text(
        '(kicad_sch (version 20250114) (generator "open_kicad_mcp") (generator_version "9.0")'
        ' (uuid "11111111-1111-4111-8111-111111111111") (paper "A4") (lib_symbols)'
        ' (label "X" (at 101.6 50.8 0) (effects (font (size 1.27 1.27)))'
        ' (uuid "22222222-2222-4222-8222-222222222222"))'
        ' (sheet_instances (path "/" (page "1"))))',
        "utf-8",
    )
    erc, _ = await run_erc(real_runner, schematic)
    label = next(v for v in erc.violations if v.rule == "label_dangling")
    assert label.pos
    assert (label.pos.x, label.pos.y) == (101.6, 50.8)


@pytest.mark.kicad
@pytest.mark.parametrize(
    ("command", "flags"),
    [
        ("pcb export pdf", []),
        ("pcb export pdf", ["--mode-multipage"]),
        ("pcb export pdf", ["--mode-separate"]),
        ("pcb export svg", ["--mode-single"]),
        ("pcb export svg", ["--mode-multi"]),
        ("pcb export dxf", []),
        ("pcb export gencad", []),
        ("pcb export gerbers", []),
    ],
)
async def test_real_output_kinds(
    kicad_install: SandboxInstall,
    real_runner: CliRunner,
    tmp_path: Path,
    command: str,
    flags: list[str],
) -> None:
    board = tmp_path / "b.kicad_pcb"
    board.write_text(EMPTY_BOARD, "utf-8")
    kind = output_kind(command, int(kicad_install.version.split(".")[0]), flags)
    layers = [] if command.endswith("gencad") else ["-l", "F.Cu,Edge.Cuts"]
    target = tmp_path / "out"
    output = Output("out", target, kind)
    result = await real_runner.run([*command.split(), *flags, *layers, "-o", output, board])
    assert result.files
    assert target.is_dir() == (kind == "directory")


@pytest.mark.kicad
async def test_flags_added_after_kicad_9(kicad_install: SandboxInstall) -> None:
    """The table of additions agrees with --help of both versions."""
    probe = CliProbe(kicad_install.cli)
    present = await probe.major() >= 10
    plots = [f"pcb export {name}" for name in ("pdf", "svg", "dxf")]
    solids = [f"pcb export {name}" for name in ("step", "brep", "xao", "glb", "stl", "ply")]
    expected = {
        "cli_check_zones": [(c, "--check-zones") for c in (*plots, "pcb export gerbers")]
        + [("pcb export odb", "--check-zones")],
        "cli_drill_report": [
            ("pcb export drill", "--generate-report"),
            ("pcb export drill", "--report-path"),
        ],
        "cli_drill_tenting": [("pcb export drill", "--generate-tenting")],
        "cli_pdf_scale": [("pcb export pdf", "--scale")],
        "cli_svg_scale": [("pcb export svg", "--scale")],
        "cli_dxf_scale": [("pcb export dxf", "--scale")],
        "cli_pdf_bg_color": [("pcb export pdf", "--bg-color")],
        "cli_pdf_no_property_popups": [("pcb export pdf", "--no-property-popups")],
        "cli_no_extra_pad_thickness": [(c, "--no-extra-pad-thickness") for c in solids],
        "cli_ipc2581_bom_rev": [("pcb export ipc2581", "--bom-rev")],
        "cli_pcb_export_ps": [("pcb export ps", "--layers")],
        "cli_pcb_export_stats": [("pcb export stats", "--format")],
        "cli_variant": [(c, "--variant") for c in (*plots, *solids, "pcb export vrml")],
    }
    for capability, uses in expected.items():
        for command, flag in uses:
            has = await probe.has_flag(command, flag)
            # A KiCad 9 point release may have back-ported one (9.0.9: drill reports).
            assert has or not present, (command, flag)
            if not has:
                with pytest.raises(OkmError) as caught:
                    await probe.require(command, flag)
                fields = caught.value.fields
                assert (fields["capability"], fields["required_version"]) == (capability, "10")


def test_entry_is_one_plain_name_in_a_directory() -> None:
    assert Output("d", kind="directory", entry="a.wrl").entry == "a.wrl"
    for bad in ("", ".", "..", "a/b", "../a", "/a", "a\\b", "a\0"):
        with pytest.raises(ValueError, match="entry"):
            Output("d", kind="directory", entry=bad)
    with pytest.raises(ValueError, match="entry"):
        Output("d", entry="a.wrl")


@pytest.mark.skipif(sys.platform == "win32", reason="the fake CLI is a script")
async def test_entry_publishes_the_files_written_beside_it(tmp_path: Path) -> None:
    body = (
        "folder = os.path.join(os.path.dirname(args[0]), 'parts'); os.mkdir(folder)\n"
        "open(args[0], 'w').write('main'); open(os.path.join(folder, 'c'), 'w').write('part')"
    )
    runner, out = CliRunner(fake_cli(tmp_path, body)), tmp_path / "out"
    output = Output("stage", out, "directory", entry="a.wrl")
    (out / "parts").mkdir(parents=True)
    (out / "parts/mine").write_text("keep")
    result = await runner.run([output])
    assert result.argv[-1].endswith("/stage/a.wrl")
    assert {p.relative_to(out.resolve()).as_posix() for p in result.files} == {"a.wrl", "parts/c"}
    assert (out / "parts/mine").read_text() == "keep"

    (out / "a.wrl").unlink()  # the folder's other file still exists, so nothing may be written
    (out / "parts/c").write_text("older")
    with pytest.raises(OkmError) as caught:
        await runner.run([output], overwrite=False)
    assert caught.value.reason == "output_exists"
    assert not (out / "a.wrl").exists()
    assert (out / "parts/c").read_text() == "older"

    elsewhere = tmp_path / "elsewhere"
    (out / "parts").rename(elsewhere)
    (out / "parts").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(OkmError) as caught:
        await runner.run([output])
    assert caught.value.reason == "output_is_design_file"
    assert not (out / "a.wrl").exists()
    assert (elsewhere / "c").read_text() == "older"

    only_part = fake_cli(tmp_path, body.replace("open(args[0], 'w').write('main'); ", ""))
    with pytest.raises(OkmError) as caught:
        await CliRunner(only_part).run([output])
    assert caught.value.fields["missing_outputs"] == ["stage"]


# Embedded files ---------------------------------------------------------------------------------


async def test_documents_with_damaged_embedded_files_never_reach_kicad(tmp_path: Path) -> None:
    runner = CliRunner(fake_cli(tmp_path, "open(args[-1], 'a').close()\n"))
    good = embedded_files.pack("a.pdf", "datasheet", b"content")
    damaged = replace(good, checksum="0" * 32)
    library = tmp_path / "lib.pretty"
    library.mkdir()
    for name, text in (
        ("a.kicad_pcb", "(kicad_pcb (footprint))"),
        ("a.kicad_sch", "(kicad_sch (lib_symbols))"),
        ("a.kicad_sym", "(kicad_symbol_lib (symbol))"),
        ("lib.pretty/a.kicad_mod", "(footprint)"),
    ):
        path = tmp_path / name
        ran = tmp_path / "ran"
        for file in (None, good, damaged):
            document = parse(text)
            if file:  # inside a symbol or footprint where the document has one
                owner = next(document.root.nodes(), document.root)
                embedded_files.add(owner, file)
            path.write_bytes(document.to_bytes())
            arguments = [path if path.parent == tmp_path else library, str(ran)]
            if file is not damaged:
                await runner.run(arguments)
                assert ran.exists()
                ran.unlink()
                continue
            with pytest.raises(OkmError) as caught:
                await runner.run(arguments)
            assert caught.value.reason == "checksum_mismatch"
            assert not ran.exists()
            assert caught.value.fields["document"] == path.name
    with pytest.raises(OkmError):
        await runner.run([tmp_path / "a.kicad_pro", str(ran)])
    assert not ran.exists()


async def test_documents_without_embedded_files_are_not_parsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(embedded_files, "parse", None)
    path = tmp_path / "a.kicad_pcb"
    path.write_text("(kicad_pcb)")
    await CliRunner(fake_cli(tmp_path, "")).run([path])


def test_what_is_only_too_large_is_left_to_kicad(monkeypatch: pytest.MonkeyPatch) -> None:
    document = parse("(kicad_pcb)")
    embedded_files.add(document.root, embedded_files.pack("a", "other", b"content"))
    monkeypatch.setattr(embedded_files.unpack, "__kwdefaults__", {"limit": 3})
    embedded_files.check_document(document.to_bytes(), "a.kicad_pcb")
    embedded_files.check_document(b"(kicad_pcb (embedded_files", "broken.kicad_pcb")
