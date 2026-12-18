# SPDX-License-Identifier: Apache-2.0
"""The pieces of a simulation run that need neither kicad-cli nor ngspice."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad import simulation as sim

NETLIST = """.title KiCad schematic
.include "/x/opa.lib"
VJ1 /VIN GND DC 5
R1 /VIN /OUT 10k
R2 /OUT GND 4.7k
C1 /OUT GND 1u
XU1 /OUT /VIN NC-1 OPA
.end
"""


def test_numbers_with_spice_suffixes() -> None:
    assert sim.spice_number("4.7k") == pytest.approx(4700)
    assert sim.spice_number("1meg") == pytest.approx(1e6)
    assert sim.spice_number("10mV") == pytest.approx(0.01)
    assert sim.spice_number(2) == 2.0
    with pytest.raises(OkmError):
        sim.spice_number("ten")


def test_model_fields() -> None:
    model = sim.Model("builtin", device="V", type="SIN", params={"dc": 0.0, "ampl": "1", "f": 1e3})
    assert sim.model_fields(model, {"1": "+", "2": "-"}) == {
        "Sim.Device": "V",
        "Sim.Type": "SIN",
        "Sim.Pins": "1=+ 2=-",
        "Sim.Params": "dc=0 ampl=1 f=1000",
    }
    assert sim.model_fields(None, None) == {}
    with pytest.raises(OkmError, match="needs library"):
        sim.model_fields(sim.Model("spice_library", name="OPA"), None)
    with pytest.raises(OkmError, match="ibis_model"):
        sim.model_fields(sim.Model("ibis", library="a.ibs", name="X", ibis_pin="1"), None)
    raw = sim.model_fields(sim.Model("raw", device="SPICE", params={"model": "1k 2"}), None)
    assert raw["Sim.Params"] == 'model="1k 2"'


def test_library_is_read_not_run(tmp_path: Path) -> None:
    library = tmp_path / "parts.lib"
    library.write_text("* parts\n.SUBCKT OPA 1 2 3 4 5 params: gain=1\n.ends\n.model D1N D\n")
    found = sim.check_library(library, "opa")
    assert (found.found, found.ports, found.names) == (True, 5, ("OPA", "D1N"))
    assert not sim.check_library(tmp_path / "none.lib", "x").found


def test_netlist_nodes_elements_and_probes() -> None:
    netlist = sim.Netlist.parse(NETLIST)
    assert netlist.nodes == ["/VIN", "/OUT", "NC-1"]
    assert netlist.node("OUT") == "/OUT"
    assert netlist.node("gnd") == "0"
    assert netlist.element("J1").name == "VJ1"
    assert netlist.element("U1").nodes == (
        "/OUT",
        "/VIN",
        "NC-1",
    )
    assert sim.probe("V(OUT)", netlist).vector == "v(/OUT)"
    assert sim.probe("I(R1)", netlist).vector == "@r1[i]"
    assert sim.probe("I(J1)", netlist).vector == "i(vj1)"
    assert sim.probe("i(R1:2)", netlist).sign == -1
    assert sim.probe("P(R2)", netlist).save == "@r2[p]"
    with pytest.raises(OkmError) as caught:
        sim.probe("V(NOPE)", netlist)
    assert caught.value.kind.value == "not_found"
    with pytest.raises(OkmError):
        sim.probe("I(U1:3)", netlist)
    swept = netlist.with_value("C1", 2.2e-6)
    assert "C1 /OUT GND 2.2e-06" in swept.text()
    assert "C1 /OUT GND 1u" in netlist.text()
    with pytest.raises(OkmError, match="swept"):
        netlist.with_value("U1", 1)


def test_the_deck_reaches_neither_shell_nor_control_language() -> None:
    for line in (".control", "shell rm -rf /", ".param a=1\n.control", ".endc", "quit"):
        with pytest.raises(OkmError):
            sim.check_directive(line, "directives")
    assert sim.check_directive(" .param r=1k ", "directives") == ".param r=1k"
    with pytest.raises(OkmError):
        sim.analysis_line({"kind": "custom", "command": ".tran 1u 1m\n.control"})
    netlist = sim.Netlist.parse(NETLIST)
    probes = [sim.probe("V(OUT)", netlist), sim.probe("I(R1)", netlist)]
    deck = sim.deck(netlist, {"kind": "tran", "step": "1u", "stop": "5m"}, probes, [], {})
    assert deck.count(".end\n") == 1
    assert ".control" not in deck
    assert ".tran 1e-06 0.005" in deck
    assert ".save all @r1[i]" in deck
    sim.scan_netlist(deck, "circuit.cir", Path("/"), [Path("/x")])  # our own circuit passes
    models = [Path("/opt/ngspice/lib/ngspice/analog.cm")]
    assert sim.control({"kind": "tran"}, probes, models, "lta") == (
        "* open-kicad-mcp control file\n.control\nset ngbehavior=lta\n"
        "codemodel /opt/ngspice/lib/ngspice/analog.cm\nset filetype=ascii\nsource circuit.cir\n"
        "run\nwrite result.raw v(/OUT) @r1[i]\nquit\n.endc\n.end\n"
    )


@pytest.mark.parametrize(
    ("analysis", "line"),
    [
        ({"kind": "op"}, ".op"),
        ({"kind": "dc", "source": "VJ1", "start": 0, "stop": 5, "step": "0.1"}, ".dc VJ1 0 5 0.1"),
        (
            {"kind": "ac", "scale": "dec", "points": 10, "fstart": 1, "fstop": "1meg"},
            ".ac dec 10 1 1000000",
        ),
        (
            {"kind": "tran", "step": "1u", "stop": "1m", "max_step": "1u"},
            ".tran 1e-06 0.001 0 1e-06",
        ),
        (
            {"kind": "noise", "output": "out", "input_source": "VJ1", "points": 5, "fstart": 1,
             "fstop": 1e3},
            ".noise v(out) VJ1 dec 5 1 1000",
        ),
        ({"kind": "custom", "command": ".tf v(out) VJ1"}, ".tf v(out) VJ1"),
    ],
)  # fmt: skip
def test_analysis_lines(analysis: dict[str, object], line: str) -> None:
    assert sim.analysis_line(analysis) == line


def test_analysis_needs_its_arguments() -> None:
    with pytest.raises(OkmError, match="stop"):
        sim.analysis_line({"kind": "tran", "step": 1})


def test_raw_files() -> None:
    op = sim.parse_raw(
        "Title: x\nPlotname: Operating Point\nFlags: real\nNo. Variables: 2\nNo. Points: 1\n"
        "Variables:\n\t0\tv(/out)\tvoltage\n\t1\t@r1[i]\tcurrent\nValues:\n 0\t1.5\n\t2.5e-4\n"
    )
    assert sim.with_scale(op, 2).scale is None
    assert [v.values[0].real for v in op.vectors] == [1.5, 2.5e-4]
    ac = sim.parse_raw(
        "Plotname: AC Analysis\nFlags: complex\nNo. Variables: 2\nNo. Points: 2\nVariables:\n"
        "\t0\tfrequency\tfrequency\n\t1\tv(/out)\tvoltage\nValues:\n"
        " 0\t1,0\n\t3,4\n 1\t10,0\n\t0,1\n"
    )
    plot = sim.with_scale(ac, 1)
    assert plot.scale is not None
    assert sim.real_values(plot.scale.values) == [1, 10]
    assert sim.real_values(plot.vectors[0].values) == [5, 1]
    with pytest.raises(OkmError):
        sim.with_scale(ac, 3)


def test_measurements() -> None:
    n = 2001
    t = [i / (n - 1) * 1e-3 for i in range(n)]  # one period of 1 kHz
    y = [2 * math.sin(2 * math.pi * 1e3 * x) + 0.5 for x in t]
    assert sim.measure("pp", t, y)["value"] == pytest.approx(4, rel=1e-4)
    assert sim.measure("avg", t, y)["value"] == pytest.approx(0.5, abs=1e-4)
    assert sim.measure("rms", t, y)["value"] == pytest.approx(math.sqrt(2 + 0.25), rel=1e-4)
    assert sim.measure("integral", t, y)["value"] == pytest.approx(0.5e-3, rel=1e-3)
    assert sim.measure("value_at", t, y, at=0.25e-3)["value"] == pytest.approx(2.5, rel=1e-4)
    assert sim.measure("max", t, y, start=0.5e-3)["value"] == pytest.approx(0.5, abs=0.01)
    fourier = sim.measure("fourier", t, y, fundamental=1e3)
    assert fourier["value"] == pytest.approx(2, rel=1e-3)
    assert fourier["thd"] < 1e-3
    with pytest.raises(OkmError):
        sim.measure("value_at", t, y, at=1)


def test_sweep_values_and_decimation() -> None:
    values = sim.sweep_values(None, "E6", "470n", "2.2u")
    assert values == pytest.approx([470e-9, 680e-9, 1e-6, 1.5e-6, 2.2e-6])
    assert sim.sweep_values(["1k", 2000], None, None, None) == [1000, 2000]
    x = list(range(10_000))
    y = [0.0] * 10_000
    y[4321] = 9.0
    _xs, ys = sim.decimate(x, y, 100)
    assert len(ys) <= 100
    assert max(ys) == 9.0


def test_ngspice_is_found_never_installed(tmp_path: Path) -> None:
    with pytest.raises(OkmError) as caught:
        sim.locate_ngspice({"OKM_NGSPICE": str(tmp_path / "none"), "PATH": ""})
    error = caught.value
    assert (error.reason, error.fields["searched"]) == (
        "ngspice_not_found",
        [str(tmp_path / "none")],
    )
    with pytest.raises(OkmError) as caught:
        sim.locate_ngspice({"PATH": str(tmp_path)})
    assert "PATH:ngspice" in caught.value.fields["searched"]


def test_scrubbed_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("KICAD_API_SOCKET", "OKM_DIGIKEY_CLIENT_SECRET", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "secret")
    env = sim.scrubbed_env(tmp_path)
    assert env["HOME"] == str(tmp_path)
    assert "PATH" in env
    assert not {"KICAD_API_SOCKET", "OKM_DIGIKEY_CLIENT_SECRET", "AWS_SECRET_ACCESS_KEY"} & set(env)


@pytest.mark.parametrize(
    "line",
    [
        ".CONTROL",
        ".con\n+trol",
        ".con\n+ trol",
        "  .Endc",
        "SHELL rm -rf ~",
        "wrdata /tmp/x v(1)",
        "write /tmp/x",
        "wrs2p /tmp/x",
        "source /tmp/evil.sp",
        "setcs sourcepath = ( /tmp )",
        "set sourcepath = ( /tmp )",
        "save /tmp/x",
    ],
)
def test_control_language_is_refused(line: str, tmp_path: Path) -> None:
    with pytest.raises(OkmError) as caught:
        sim.scan_netlist(f".title x\nR1 1 0 1k\n{line}\n.end\n", "x.cir", tmp_path, [tmp_path])
    assert caught.value.reason == "spice_control_blocked"


def test_includes_must_stay_inside(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "ok.lib").write_text(".lib fast\n.model D1 D\n.endl\n")
    sim.scan_netlist('.include "ok.lib"\n.lib ok.lib fast\n.save all\n', "x", project, [project])
    for line in (".include ../secret.lib", ".inc /etc/hosts", ".lib '/etc/hosts' typ"):
        with pytest.raises(OkmError) as caught:
            sim.scan_netlist(line, "x", project, [project])
        assert caught.value.reason == "include_outside_allowed"
    (project / "loop.inc").write_text('.include "loop.inc"\n')
    sim.scan_netlist('.include "loop.inc"', "x", project, [project])  # no endless loop


def test_code_models_come_only_from_beside_ngspice(tmp_path: Path) -> None:
    program = tmp_path / "install" / "bin" / "ngspice"
    program.parent.mkdir(parents=True)
    program.write_text("")
    assert sim.code_models(str(program)) == []
    models = tmp_path / "install" / "lib" / "ngspice"
    models.mkdir(parents=True)
    for name in ("spice2poly.cm", "analog.cm", "notes.txt"):
        (models / name).write_text("")
    assert [p.name for p in sim.code_models(str(program))] == ["analog.cm", "spice2poly.cm"]
    assert sim.uses_xspice(sim.Netlist.parse(".title\nA1 1 2 amp\n.end\n"))
    assert not sim.uses_xspice(sim.Netlist.parse(NETLIST))
