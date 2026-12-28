# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path

import pytest

from harness.runner.drivers import okm_config
from harness.runner.engine import Engine
from harness.runner.isolation import base_env
from harness.runner.live import relay
from harness.runner.scenarios import Step, act, load_scenario, on_release
from open_kicad_mcp.kicad.sandbox import SandboxInstall


def test_global_tables_go_to_the_private_configuration(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    act(Step(write={"file": "{config}/sym-lib-table", "text": "{work}/x"}), work)
    folder = Path(base_env(tmp_path)["KICAD_CONFIG_HOME"]) / "10.0"
    assert (folder / "sym-lib-table").read_text() == f"{work}/x"


def test_the_relay_passes_bytes_to_its_target_only() -> None:
    async def run(folder: Path) -> bytes:
        async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.write(b"<" + await reader.read(100))
            writer.close()

        server = await asyncio.start_unix_server(echo, str(folder / "far"))
        async with server, relay(folder / "near", folder / "far"):
            reader, writer = await asyncio.open_unix_connection(str(folder / "near"))
            writer.write(b"hi")
            reply = await reader.read()
            writer.close()
        assert not (folder / "near").exists()
        return reply

    with tempfile.TemporaryDirectory(prefix="okm-t-") as name:
        assert asyncio.run(run(Path(os.path.realpath(name)))) == b"<hi"


@pytest.mark.kicad
def test_a_scenario_gets_its_own_kicad(kicad_install: SandboxInstall) -> None:
    board = "{work}/demo/demo.kicad_pcb"
    expect = {"values": {"ipc.responsive": True, "open_documents.*.path": [board]}}
    raw = {
        "id": "S",
        "title": "t",
        "fixture": "F-DEMO",
        "kicad": "demo/demo.kicad_pcb",
        "kicad_version": kicad_install.version.split(".")[0],
        "step": [
            {"write": {"file": "x", "text": ""}},
            {"tool": "get_kicad_status", "expect": expect},
        ],
    }
    # kicad_version builds the fixture in the format that this KiCad opens.
    engine = Engine(okm_config(), None, [kicad_install])
    asyncio.run(engine.run(load_scenario(raw, "x")))
    assert [step.problems for step in engine.results.okm] == [[], []]


def test_a_scenario_for_a_missing_kicad_is_skipped() -> None:
    raw = {
        "id": "S",
        "title": "t",
        "fixture": "F-EMPTY",
        "kicad_version": "9",
        "step": [{"write": {"file": "x", "text": ""}}, {"tool": "get_kicad_status"}],
    }
    engine = Engine(okm_config(), None, [])
    asyncio.run(engine.run(load_scenario(raw, "x")))
    found = [(step.verdict, step.problems) for step in engine.results.okm]
    assert found == [("skipped", ["KiCad 9 is not installed"])] * 2


def test_a_scenario_for_a_newer_kicad_is_skipped() -> None:
    raw = {"id": "S", "title": "t", "fixture": "F-EMPTY", "min_kicad": "10"}
    scenario = on_release(
        [load_scenario({**raw, "step": [{"tool": "get_kicad_status"}]}, "x")], "9"
    )
    engine = Engine(okm_config(), None, [])
    asyncio.run(engine.run(scenario[0]))
    found = [(step.verdict, step.problems) for step in engine.results.okm]
    assert found == [("skipped", ["needs KiCad 10 or newer"])]
