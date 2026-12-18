# SPDX-License-Identifier: Apache-2.0
"""run_simulation: the schematic's SPICE netlist from kicad-cli, run in ngspice (A-INV-SCH-05)."""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import simulation as sim
from open_kicad_mcp.kicad.cli import Output
from open_kicad_mcp.kicad.schematic.edit import sheet_path
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

Number = float | str


class AnalysisInput(ToolInput):
    kind: Literal["op", "dc", "ac", "tran", "pz", "noise", "sp", "fft", "custom"]
    source: str | None = None
    start: Number | None = None
    stop: Number | None = None
    step: Number | None = None
    source2: str | None = None
    start2: Number | None = None
    stop2: Number | None = None
    step2: Number | None = None
    scale: Literal["dec", "oct", "lin"] | None = None
    points: Annotated[int | None, Field(ge=1, le=100_000)] = None
    fstart: Number | None = None
    fstop: Number | None = None
    max_step: Number | None = None
    input_pos: str | None = None
    input_neg: str | None = None
    output_pos: str | None = None
    output_neg: str | None = None
    transfer: Literal["vol", "cur"] | None = None
    find: Literal["pol", "zer", "pz"] | None = None
    output: str | None = None
    ref: str | None = None
    input_source: str | None = None
    signals: list[str] | None = None
    window: Literal["none", "rectangular", "hanning", "hamming", "blackman", "flattop"] | None = (
        None
    )
    command: str | None = None


class MeasurementInput(ToolInput):
    signal: str
    kind: Literal["min", "max", "avg", "rms", "pp", "integral", "value_at", "fourier"]
    start: Annotated[Number | None, Field(alias="from")] = None
    to: Number | None = None
    at: Number | None = None
    fundamental: Number | None = None


class SweepInput(ToolInput):
    reference: str
    field: Literal["Value"] = "Value"
    values: list[Number] | None = None
    e_series: Literal["E3", "E6", "E12", "E24", "E48", "E96", "E192"] | None = None
    min: Number | None = None
    max: Number | None = None


class SaveInput(ToolInput):
    voltages: bool = True
    currents: bool = False
    power: bool = False


class PlotInput(ToolInput):
    signals: list[str] | None = None
    x_scale: Literal["lin", "log"] = "lin"
    y_scale: Literal["lin", "log"] = "lin"


class SimulationInput(ToolInput):
    project: Annotated[
        str | None, Field(description="The project; its root schematic is used.")
    ] = None
    schematic: Annotated[str | None, Field(description="The root schematic.")] = None
    analysis: AnalysisInput
    directives: Annotated[
        list[str] | None, Field(description=".param, .include, .lib, .options, ... lines.")
    ] = None
    probes: Annotated[
        list[str] | None, Field(description="V(net), I(R1), I(R1:2), P(R1); all node voltages.")
    ] = None
    measurements: list[MeasurementInput] | None = None
    sweep: SweepInput | None = None
    save: SaveInput | None = None
    compatibility_mode: Literal["ngspice", "psa", "lta", "ltpsa", "hspice", "spice3"] = "ngspice"
    variant: str | None = None
    output_dir: str | None = None
    plot: PlotInput | None = None
    workbook: str | None = None
    max_points: Annotated[int, Field(ge=10, le=100_000)] = 2000
    timeout_seconds: Annotated[float, Field(gt=0, le=3600)] = 120


class SimVector(Record):
    name: str
    unit: str
    x: list[float] | None = None
    values: list[float]


class Measurement(Record):
    signal: str
    kind: str
    value: float
    unit: str
    harmonics: list[float] | None = None
    thd: float | None = None


class SimRun(Record):
    sweep_value: float | None = None
    op: dict[str, dict[str, float]] | None = None
    vectors: list[SimVector]
    measurements: list[Measurement]


class SimFile(Record):
    kind: str
    path: str


class SimulationOutput(ToolOutput):
    analysis: dict[str, Any]
    runs: list[SimRun]
    files: list[SimFile]
    ngspice_version: str | None
    netlist_warnings: list[str]
    errors_from_ngspice: str
    elapsed_seconds: float


def _root(args: SimulationInput, ctx: ToolContext) -> Path:
    if (args.project is None) == (args.schematic is None):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give either project or schematic.",
            field="project",
            reason="exactly_one_of",
        )
    if args.schematic is not None:
        return sheet_path(ctx, args.schematic)
    root = resolve_project(args.project or "", ctx.settings).roles["root_schematic"]
    return sheet_path(ctx, str(root))


def _unit(probe: sim.Probe) -> str:
    return sim.UNITS[probe.kind]


async def run_simulation(args: SimulationInput, ctx: ToolContext) -> SimulationOutput:
    started = time.monotonic()
    if args.workbook is not None:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "Writing a KiCad simulator workbook is not supported yet.",
            capability="sim_workbook",
        )
    analysis = args.analysis.model_dump(exclude_none=True)
    sim.analysis_line(analysis)  # checks the arguments before anything runs
    directives = [sim.check_directive(d, "directives") for d in args.directives or ()]
    root = _root(args, ctx)
    out_dir = resolve_path(args.output_dir, ctx.settings) if args.output_dir else None
    sweep = None
    if args.sweep is not None:
        s = args.sweep
        sweep = sim.sweep_values(s.values, s.e_series, s.min, s.max)
    program = sim.locate_ngspice()
    runner = ctx.kicad.cli_runner()
    netlist_out = Output("netlist.cir")
    command: list[Any] = ["sch", "export", "netlist", "--format", "spice", "-o", netlist_out]
    if args.variant:
        command += ["--variant", args.variant]
    exported = await runner.run([*command, root])
    netlist_text = exported.contents[netlist_out.name].decode("utf-8", "replace")
    # The schematic is untrusted: nothing in it may reach ngspice's control language.
    allowed = [root.parent, *ctx.settings.allowed_roots, *sim.kicad_model_folders(runner.path)]
    sim.scan_netlist("\n".join([netlist_text, *directives]), root.name, root.parent, allowed)
    netlist = sim.Netlist.parse(netlist_text)
    texts = args.probes or [f"V({n})" for n in netlist.nodes]
    wanted = dict.fromkeys(texts)
    for m in args.measurements or ():
        wanted.setdefault(m.signal, None)
    if args.plot and args.plot.signals:
        for signal in args.plot.signals:
            wanted.setdefault(signal, None)
    by_text = {t: sim.probe(t, netlist) for t in wanted}
    probes = list(by_text.values())
    save = (args.save or SaveInput()).model_dump()
    runs: list[SimRun] = []
    files: list[SimFile] = []
    version = None
    log_tail = ""
    with tempfile.TemporaryDirectory(prefix="okm-sim-") as temporary:
        folder = Path(temporary)
        version = await sim.ngspice_version(program, folder)
        if args.analysis.kind == "sp" and (version is None or float(version) < 39):
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"ngspice {version or '(unknown version)'} has no S-parameter analysis.",
                capability="ngspice_sp",
                required_version="ngspice 39",
            )
        models = sim.code_models(program)
        if not models and sim.uses_xspice(netlist):
            ctx.warn(
                "xspice_models_unavailable",
                "The circuit uses XSPICE devices, but no code models were found beside ngspice.",
            )
        plots: list[tuple[float | None, sim.Plot]] = []
        for value in sweep or [None]:
            assert args.sweep is None or value is not None
            used = netlist if value is None else netlist.with_value(args.sweep.reference, value)  # type: ignore[union-attr]
            run_dir = folder / f"run{len(plots)}"
            run_dir.mkdir()
            circuit = sim.deck(used, analysis, probes, directives, save)
            script = sim.control(analysis, probes, models, args.compatibility_mode)
            result = await sim.run_ngspice(program, circuit, script, run_dir, args.timeout_seconds)
            log_tail = sim.check_run(result, run_dir, args.timeout_seconds)[-2000:]
            name = "spectrum.raw" if args.analysis.kind == "fft" else "result.raw"
            raw = sim.parse_raw((run_dir / name).read_text("utf-8", "replace"))
            plots.append((value, sim.with_scale(raw, len(probes))))
            if out_dir is not None:
                files += _write_files(out_dir, len(plots), bool(sweep), plots[-1][1], run_dir)
        for value, plot in plots:
            runs.append(_run_result(value, plot, by_text, args))
    if out_dir is not None and args.plot is not None:
        files.append(_plot(out_dir, plots, by_text, args))
    return SimulationOutput(
        analysis=analysis,
        runs=runs,
        files=files,
        ngspice_version=version,
        netlist_warnings=[str(w.get("message", w)) for w in exported.warnings],
        errors_from_ngspice=log_tail if "error" in log_tail.lower() else "",
        elapsed_seconds=round(time.monotonic() - started, 3),
    )


def _write_files(
    out_dir: Path, number: int, swept: bool, plot: sim.Plot, run_dir: Path
) -> list[SimFile]:
    out_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"_{number}" if swept else ""
    written = []
    for kind, source, name in (
        ("netlist", "circuit.cir", f"netlist{suffix}.cir"),
        ("log", "ngspice.log", f"ngspice{suffix}.log"),
    ):
        if (run_dir / source).exists():
            target = out_dir / name
            target.write_text((run_dir / source).read_text("utf-8", "replace"), "utf-8")
            written.append(SimFile(kind=kind, path=str(target)))
    x = sim.real_values(plot.scale.values) if plot.scale else [0.0]
    columns = {v.name: sim.real_values(v.values) for v in plot.vectors}
    csv = out_dir / f"results{suffix}.csv"
    sim.write_csv(csv, plot.scale.name if plot.scale else "point", x, columns)
    written.append(SimFile(kind="csv", path=str(csv)))
    return written


def _plot(
    out_dir: Path,
    plots: list[tuple[float | None, sim.Plot]],
    by_text: dict[str, sim.Probe],
    args: SimulationInput,
) -> SimFile:
    assert args.plot is not None
    signals = args.plot.signals or list(by_text)
    series: dict[str, tuple[list[float], list[float]]] = {}
    for value, plot in plots:
        if plot.scale is None:
            raise sim.invalid("An operating point cannot be plotted.", "plot", "no_scale")
        found = _series(plot, by_text)
        for signal in signals:
            name = signal if value is None else f"{signal} @ {value:.4g}"
            series[name] = found[signal]
    path = out_dir / "plot.png"
    out_dir.mkdir(parents=True, exist_ok=True)
    sim.write_plot(path, series, x_log=args.plot.x_scale == "log", y_log=args.plot.y_scale == "log")
    return SimFile(kind="plot", path=str(path))


def _series(
    plot: sim.Plot, by_text: dict[str, sim.Probe]
) -> dict[str, tuple[list[float], list[float]]]:
    """Each probe's (x, y), by the text it was asked for. Vectors come in the order asked."""
    x = sim.real_values(plot.scale.values) if plot.scale else [0.0]
    return {
        text: (x, [probe.sign * v for v in sim.real_values(vector.values)])
        for (text, probe), vector in zip(by_text.items(), plot.vectors, strict=True)
    }


def _run_result(
    value: float | None, plot: sim.Plot, by_text: dict[str, sim.Probe], args: SimulationInput
) -> SimRun:
    series = _series(plot, by_text)
    if plot.scale is None:
        op: dict[str, dict[str, float]] = {"nets": {}, "currents": {}, "power": {}}
        group = {"voltage": "nets", "current": "currents", "power": "power"}
        for text, probe in by_text.items():
            op[group[probe.kind]][probe.label[2:-1]] = series[text][1][0]
        return SimRun(sweep_value=value, op=op, vectors=[], measurements=[])
    vectors = []
    for text, probe in by_text.items():
        xs, ys = sim.decimate(*series[text], args.max_points)
        vectors.append(SimVector(name=probe.label, unit=_unit(probe), x=xs, values=ys))
    measurements = []

    def number(raw: Number | None, name: str) -> float | None:
        return None if raw is None else sim.spice_number(raw, f"measurements.{name}")

    for m in args.measurements or ():
        found = sim.measure(
            m.kind,
            *series[m.signal],
            start=number(m.start, "from"),
            stop=number(m.to, "to"),
            at=number(m.at, "at"),
            fundamental=number(m.fundamental, "fundamental"),
        )
        unit = _unit(by_text[m.signal])
        if m.kind == "integral":
            unit = f"{unit}*{sim.UNITS.get(plot.scale.unit, plot.scale.unit)}"
        measurements.append(Measurement(signal=m.signal, kind=m.kind, unit=unit, **found))
    return SimRun(sweep_value=value, vectors=vectors, measurements=measurements)
