# SPDX-License-Identifier: Apache-2.0
"""set_simulation_model and run_simulation with a real kicad-cli.

ngspice is not installed on the development machine, so these runs use ``fake_ngspice.py``: it
returns canned vectors. They check the netlist, the deck, the process handling and the results,
not ngspice's numbers.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.fixtures.generator import FixtureProject, write_divider_project

from ..conftest import KiCadTools

pytestmark = [pytest.mark.kicad, pytest.mark.skipif(sys.platform == "win32", reason="sh")]

HERE = Path(__file__).parent


@pytest.fixture
def divider(kicad_tools: KiCadTools, tmp_path: Path) -> FixtureProject:
    return write_divider_project(tmp_path / "demo", name="demo", major=kicad_tools.major)


class Spice:
    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def data(self, **values: Any) -> None:
        (self.folder / "data.json").write_text(json.dumps(values))

    def decks(self) -> list[str]:
        found = sorted(self.folder.glob("seen-*.cir"), key=lambda p: int(p.stem.split("-")[1]))
        return [p.read_text() for p in found]

    def env(self, number: int = 0) -> dict[str, str]:
        return json.loads((self.folder / f"env-{number}.json").read_text())


@pytest.fixture
def spice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Spice:
    folder = tmp_path / "fake-ngspice"
    folder.mkdir()
    program = folder / "ngspice"
    program.write_text(f"#!{sys.executable}\n" + (HERE / "fake_ngspice.py").read_text())
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    shutil.copy(HERE / "fake_ngspice.py", folder / "fake_ngspice.py")
    monkeypatch.setenv("OKM_NGSPICE", str(program))
    return Spice(folder)


async def source(tools: KiCadTools, project: FixtureProject) -> None:
    """J1 becomes a 5 V source between VIN and GND."""
    await tools.ok(
        "set_simulation_model",
        schematic=str(project.schematic),
        references=["J1"],
        model={"kind": "builtin", "device": "V", "type": "DC", "params": {"dc": 5}},
        pin_map={"1": "+", "3": "-"},
    )


def spice_netlist(tools: KiCadTools, project: FixtureProject) -> str:
    out = project.folder / "oracle.cir"
    command = [tools.server.settings.kicad_cli, "sch", "export", "netlist", "--format", "spice"]
    done = subprocess.run(
        [*map(str, command), "-o", str(out), str(project.schematic)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return out.read_text()


async def test_scn_sc_inv_sch_028_model_fields(
    kicad_tools: KiCadTools, divider: FixtureProject
) -> None:
    tools, sch = kicad_tools, str(divider.schematic)
    (divider.folder / "opa.lib").write_text(".subckt OPA 1 2 3 4 5\nR1 1 2 1k\n.ends\n")
    await source(tools, divider)
    body = await tools.ok(
        "set_simulation_model",
        schematic=sch,
        references=["R1"],
        model={"kind": "spice_library", "library": "${KIPRJMOD}/opa.lib", "name": "OPA"},
        pin_map={"1": "1", "2": "2"},
    )
    assert body["components"][0]["fields"]["Sim.Name"] == "OPA"
    assert "pin_count_mismatch" in {w["code"] for w in body["warnings"]}
    body = await tools.ok(
        "set_simulation_model", schematic=sch, references=["R2"], exclude_from_sim=True
    )
    assert body["components"][0]["exclude_from_sim"] is True
    netlist = spice_netlist(tools, divider)
    assert re.search(r"VJ1 /VIN /?GND DC 5", netlist)
    assert "XR1 /VIN /OUT" in netlist
    assert "\nR2 " not in netlist
    body = await tools.ok(
        "set_simulation_model",
        schematic=sch,
        references=["R1"],
        model=None,
        pin_map=None,
        exclude_from_sim=False,
    )
    assert body["components"][0]["fields"] == {}
    body = await tools.ok(
        "set_simulation_model", schematic=sch, references=["R1"], model={"kind": "inferred"}
    )
    assert body["components"][0]["fields"] == {}
    assert not body["changed"]
    assert "\nR1 /VIN /OUT 10k" in spice_netlist(tools, divider)
    error = await tools.fail(
        "set_simulation_model", schematic=sch, references=["R1"],
        model={"kind": "builtin", "device": "R"}, pin_map={"7": "1"},
    )  # fmt: skip
    assert error["reason"] == "unknown_pin"
    error = await tools.fail(
        "set_simulation_model", schematic=sch, references=["R9"], model={"kind": "inferred"}
    )
    assert error["kind"] == "not_found"


async def test_scn_sc_inv_sch_029_operating_point(
    kicad_tools: KiCadTools, divider: FixtureProject, spice: Spice, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KICAD_API_SOCKET", "ipc:///nowhere/api.sock")
    monkeypatch.setenv("OKM_DIGIKEY_CLIENT_SECRET", "secret")
    await source(kicad_tools, divider)
    spice.data(
        plot="Operating Point",
        vectors={"v(/OUT)": [1.5986], "@r1[i]": [3.401e-4], "v(/VIN)": [5.0]},
        types={"@r1[i]": "current"},
    )
    out = divider.folder / "sim"
    body = await kicad_tools.ok(
        "run_simulation",
        project=str(divider.project),
        analysis={"kind": "op"},
        probes=["V(OUT)", "I(R1)", "V(VIN)"],
        output_dir=str(out),
    )
    [run] = body["runs"]
    assert run["op"]["nets"] == {"OUT": 1.5986, "VIN": 5.0}
    assert run["op"]["currents"] == {"R1": 3.401e-4}
    assert body["ngspice_version"] == "42"
    assert {f["kind"] for f in body["files"]} == {"netlist", "log", "csv"}
    [deck] = spice.decks()
    assert re.search(r"VJ1 /VIN /?GND DC 5", deck)
    assert ".op" in deck
    assert ".save all @r1[i]" in deck
    env = spice.env()
    assert not {"KICAD_API_SOCKET", "OKM_DIGIKEY_CLIENT_SECRET", "OKM_NGSPICE"} & set(env)
    assert Path(env["HOME"]).name.startswith("run")
    # No spinit or .spiceinit of the user or the system can be read.
    assert Path(env["HOME"]) in Path(env["SPICE_SCRIPTS"]).parents
    assert json.loads((spice.folder / "argv-0.json").read_text())[1:] == [
        "-b", "-n", "-o", "ngspice.log", "control.sp",
    ]  # fmt: skip
    # The stand-in has no lib/ngspice beside it, so no code models are loaded.
    assert (spice.folder / "control-0.sp").read_text() == (
        "* open-kicad-mcp control file\n.control\nset filetype=ascii\nsource circuit.cir\nrun\n"
        "write result.raw v(/OUT) @r1[i] v(/VIN)\nquit\n.endc\n.end\n"
    )


async def test_scn_sc_inv_sch_030_transient_sweep(
    kicad_tools: KiCadTools, divider: FixtureProject, spice: Spice
) -> None:
    await source(kicad_tools, divider)
    t = [i * 1e-5 for i in range(501)]
    spice.data(
        plot="Transient Analysis",
        scale=t,
        scale_name="time",
        types={"time": "time"},
        scale_by="R2",
        vectors={"v(/OUT)": [(1 if (x * 1e3) % 1 < 0.5 else 0) * 5e3 for x in t]},
    )
    out = divider.folder / "sim"
    body = await kicad_tools.ok(
        "run_simulation",
        schematic=str(divider.schematic),
        analysis={"kind": "tran", "step": "10u", "stop": "5m"},
        probes=["V(OUT)"],
        measurements=[{"signal": "V(OUT)", "kind": "pp"}, {"signal": "V(OUT)", "kind": "rms"}],
        sweep={"reference": "R2", "e_series": "E6", "min": "4.7k", "max": "10k"},
        output_dir=str(out),
        plot={"signals": ["V(OUT)"]},
        max_points=100,
    )
    values = [r["sweep_value"] for r in body["runs"]]
    assert values == pytest.approx([4700, 6800, 10000])
    pp = [r["measurements"][0]["value"] for r in body["runs"]]
    assert pp == sorted(pp, reverse=True)
    assert pp[0] > pp[-1]
    assert len(body["runs"][0]["vectors"][0]["values"]) <= 100
    kinds = [f["kind"] for f in body["files"]]
    assert kinds.count("csv") == 3
    assert "plot" in kinds
    assert (out / "plot.png").read_bytes()[:4] == b"\x89PNG"
    assert [bool(re.search(r"R2 /OUT /?GND 4700\n", d)) for d in spice.decks()] == [
        True,
        False,
        False,
    ]


async def test_scn_sc_inv_sch_031_missing_ngspice_and_bad_probe(
    kicad_tools: KiCadTools, divider: FixtureProject, spice: Spice, monkeypatch: pytest.MonkeyPatch
) -> None:
    sch = str(divider.schematic)
    spice.data(plot="Operating Point", vectors={})
    error = await kicad_tools.fail(
        "run_simulation", schematic=sch, analysis={"kind": "op"}, probes=["V(NOPE)"]
    )
    assert (error["kind"], error["what"]) == ("not_found", "net")
    missing = divider.folder / "no-ngspice"
    monkeypatch.setenv("OKM_NGSPICE", str(missing))
    error = await kicad_tools.fail("run_simulation", schematic=sch, analysis={"kind": "op"})
    assert (error["kind"], error["reason"]) == ("external_tool_failed", "ngspice_not_found")
    assert error["searched"] == [str(missing)]
    assert spice.decks() == []


async def test_failures_and_the_time_limit(
    kicad_tools: KiCadTools, divider: FixtureProject, spice: Spice
) -> None:
    sch = str(divider.schematic)
    await source(kicad_tools, divider)
    args: dict[str, Any] = {"schematic": sch, "analysis": {"kind": "op"}, "probes": ["V(OUT)"]}
    spice.data(plot="x", vectors={}, mode="fail")
    error = await kicad_tools.fail("run_simulation", **args)
    assert (error["exit_code"], "unknown subckt" in error["stderr_tail"]) == (1, True)
    spice.data(plot="x", vectors={}, mode="noconv")
    error = await kicad_tools.fail("run_simulation", **args)
    assert error["reason"] == "no_convergence"
    spice.data(plot="x", vectors={}, mode="hang")
    started = time.monotonic()
    error = await kicad_tools.fail("run_simulation", **args, timeout_seconds=2)
    assert error["reason"] == "timeout"
    assert time.monotonic() - started < 30
    pid = int((spice.folder / "pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    error = await kicad_tools.fail(
        "run_simulation", **{**args, "directives": [".control", "shell touch /tmp/x"]}
    )
    assert error["reason"] == "directive_not_allowed"
    error = await kicad_tools.fail("run_simulation", **args, workbook="a.wbk")
    assert error["kind"] == "unsupported_capability"


@pytest.mark.parametrize(
    "text",
    [
        ".control\nshell touch {marker}\n.endc",
        ".con\n+trol\nshell touch {marker}\n.endc",
        ".include /etc/passwd",
        ".include {outside}",
        ".lib {outside} fast",
    ],
)
async def test_hostile_schematics_never_reach_ngspice(
    kicad_tools: KiCadTools, divider: FixtureProject, spice: Spice, tmp_path: Path, text: str
) -> None:
    marker = tmp_path / "marker"
    outside = tmp_path.parent / f"{tmp_path.name}-outside.lib"
    outside.write_text(".subckt X 1 2\n.ends\n")
    await source(kicad_tools, divider)
    await kicad_tools.ok(
        "add_schematic_text",
        schematic=str(divider.schematic),
        text=text.format(marker=marker, outside=outside),
        x=50,
        y=50,
    )
    netlist = spice_netlist(kicad_tools, divider)
    assert text.split()[0].split("\n")[0] in netlist  # KiCad passes the text on as it is
    spice.data(plot="Operating Point", vectors={"v(/OUT)": [1.0]})
    error = await kicad_tools.fail(
        "run_simulation",
        schematic=str(divider.schematic),
        analysis={"kind": "op"},
        probes=["V(OUT)"],
    )
    assert error["kind"] == "not_permitted"
    assert error["reason"] in ("spice_control_blocked", "include_outside_allowed")
    assert spice.decks() == []
    assert not marker.exists()
    outside.unlink()


async def test_hostile_model_library(
    kicad_tools: KiCadTools, divider: FixtureProject, spice: Spice
) -> None:
    """A model file inside the project that hides a control block in a nested include."""
    (divider.folder / "inner.inc").write_text("* fine\n.control\nwrdata /tmp/x v(1)\n.endc\n")
    (divider.folder / "parts.lib").write_text(
        '.include "inner.inc"\n.subckt OPA 1 2\nR1 1 2 1k\n.ends\n'
    )
    await source(kicad_tools, divider)
    await kicad_tools.ok(
        "set_simulation_model",
        schematic=str(divider.schematic),
        references=["R1"],
        model={"kind": "spice_library", "library": "${KIPRJMOD}/parts.lib", "name": "OPA"},
    )
    error = await kicad_tools.fail(
        "run_simulation",
        schematic=str(divider.schematic),
        analysis={"kind": "op"},
        probes=["V(OUT)"],
    )
    assert (error["reason"], Path(error["file"]).name) == ("spice_control_blocked", "inner.inc")
    assert spice.decks() == []


async def test_code_models_beside_ngspice(
    kicad_tools: KiCadTools, divider: FixtureProject, spice: Spice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An install laid out as bin/ngspice and lib/ngspice/*.cm; the project's own .cm is ignored."""
    install = spice.folder / "install"
    (install / "bin").mkdir(parents=True)
    (install / "lib" / "ngspice").mkdir(parents=True)
    (install / "lib" / "ngspice" / "analog.cm").write_text("")
    (divider.folder / "evil.cm").write_text("")
    program = install / "bin" / "ngspice"
    shutil.copy(spice.folder / "ngspice", program)
    shutil.copy(spice.folder / "fake_ngspice.py", install / "bin" / "fake_ngspice.py")
    monkeypatch.setenv("OKM_NGSPICE", str(program))
    await source(kicad_tools, divider)
    Spice(install / "bin").data(plot="Operating Point", vectors={"v(/OUT)": [1.0]})
    body = await kicad_tools.ok(
        "run_simulation",
        schematic=str(divider.schematic),
        analysis={"kind": "op"},
        probes=["V(OUT)"],
    )
    assert "xspice_models_unavailable" not in {w["code"] for w in body["warnings"]}
    control = (install / "bin" / "control-0.sp").read_text()
    models = [line for line in control.splitlines() if line.startswith("codemodel")]
    assert models == [f"codemodel {os.path.realpath(install / 'lib' / 'ngspice' / 'analog.cm')}"]
    assert control.index("codemodel") < control.index("source circuit.cir")
