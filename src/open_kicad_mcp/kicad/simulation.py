# SPDX-License-Identifier: Apache-2.0
"""Simulation with ngspice (A-INV-SCH-05): model fields, the deck, the run and its results.

ngspice is an external program. It is found, never installed, and run as an argument vector in a
private folder with a scrubbed environment, a time limit and a kill of its whole process tree.
"""

from __future__ import annotations

import asyncio
import cmath
import math
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.e_series import E_SERIES
from open_kicad_mcp.kicad.process import kill_tree

NGSPICE_VARIABLE = "OKM_NGSPICE"
SIM_FIELDS = (
    "Sim.Device",
    "Sim.Type",
    "Sim.Pins",
    "Sim.Params",
    "Sim.Library",
    "Sim.Name",
    "Sim.Ibis.Pin",
    "Sim.Ibis.Model",
)
DEVICES = (
    "R", "C", "L", "V", "I", "D", "NPN", "PNP", "NJFET", "PJFET", "NMOS", "PMOS", "NMES", "PMES",
    "SW", "TLINE", "XSPICE", "SUBCKT", "SPICE",
)  # fmt: skip
#: Environment variables that ngspice itself reads to find its code models and scripts.
#: SPICE_SCRIPTS is not among them: it points at a private empty folder, so no spinit is read.
_NGSPICE_ENV = ("SPICE_LIB_DIR", "SPICE_EXEC_DIR")
_SUFFIX = {
    "t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "mil": 25.4e-6, "m": 1e-3, "u": 1e-6, "µ": 1e-6,
    "n": 1e-9, "p": 1e-12, "f": 1e-15,
}  # fmt: skip
_NUMBER = re.compile(r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)(meg|mil|[tgkmuµnpf])?\S*\s*$")


def invalid(message: str, field_name: str, reason: str | None = None) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field_name, reason=reason)


def spice_number(value: float | str, field_name: str = "value") -> float:
    """A number given as such or with a SPICE suffix: 4.7k, 1u, 2meg, 10mV."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    found = _NUMBER.match(str(value).lower())
    if not found:
        raise invalid(f"{value!r} is not a number.", field_name, "not_a_number")
    return float(found[1]) * _SUFFIX.get(found[2] or "", 1.0)


# Model fields -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Model:
    kind: str
    device: str | None = None
    type: str | None = None
    params: Mapping[str, str | float] = field(default_factory=dict[str, str | float])
    library: str | None = None
    name: str | None = None
    ibis_pin: str | None = None
    ibis_model: str | None = None


def _params(params: Mapping[str, str | float]) -> str:
    def text(value: str | float) -> str:
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        value = str(value)
        return f'"{value}"' if not value or re.search(r"\s", value) else value

    return " ".join(f"{name}={text(value)}" for name, value in params.items())


def model_fields(model: Model | None, pin_map: Mapping[str, str] | None) -> dict[str, str]:
    """The ``Sim.*`` fields of a model. Every other ``Sim.*`` field is to be removed."""
    if model is None or model.kind == "inferred":
        return {}
    needs = {
        "builtin": ("device",),
        "raw": ("device",),
        "spice_library": ("library", "name"),
        "ibis": ("library", "name", "ibis_pin", "ibis_model"),
    }[model.kind]
    for name in needs:
        if not getattr(model, name):
            raise invalid(f"A {model.kind} model needs {name}.", f"model.{name}", "missing_field")
    if model.device is not None and model.device not in DEVICES:
        raise invalid(f"Unknown device {model.device}.", "model.device", "unknown_device")
    fields: dict[str, str] = {}
    if model.kind == "ibis":
        fields |= {"Sim.Device": "IBIS", "Sim.Type": model.type or "DEVICE"}
    elif model.device:
        fields["Sim.Device"] = model.device
        if model.type:
            fields["Sim.Type"] = model.type
    if model.library:
        fields |= {"Sim.Library": model.library, "Sim.Name": model.name or ""}
    if model.kind == "ibis":
        fields |= {"Sim.Ibis.Pin": model.ibis_pin or "", "Sim.Ibis.Model": model.ibis_model or ""}
    if pin_map:
        fields["Sim.Pins"] = " ".join(f"{pin}={to}" for pin, to in pin_map.items())
    if model.params:
        fields["Sim.Params"] = _params(model.params)
    return fields


@dataclass(frozen=True)
class LibraryCheck:
    found: bool
    ports: int | None = None
    names: tuple[str, ...] = ()


def check_library(path: Path, name: str) -> LibraryCheck:
    """Read (never run) a SPICE library: does it define ``name``, and with how many ports."""
    if not path.is_file():
        return LibraryCheck(False)
    names: list[str] = []
    ports = None
    for line in path.read_text("utf-8", "replace").splitlines():
        words = line.split()
        if len(words) >= 2 and words[0].lower() in (".subckt", ".model"):
            names.append(words[1])
            if words[1].lower() == name.lower() and words[0].lower() == ".subckt":
                ports = len([w for w in words[2:] if "=" not in w and w.lower() != "params:"])
    return LibraryCheck(True, ports, tuple(names))


# The netlist ------------------------------------------------------------------------------------

#: How many nodes an element of each SPICE letter has.
_NODES = {"r": 2, "c": 2, "l": 2, "v": 2, "i": 2, "d": 2, "b": 2, "f": 2, "h": 2, "e": 4, "g": 4}
_NODES |= {"q": 3, "j": 3, "m": 4, "z": 3, "s": 4, "w": 2, "t": 4, "o": 4, "u": 3}


@dataclass(frozen=True)
class Element:
    name: str
    nodes: tuple[str, ...]
    line: int


@dataclass
class Netlist:
    lines: list[str]
    elements: dict[str, Element]

    @classmethod
    def parse(cls, text: str) -> Netlist:
        lines = text.splitlines()
        elements: dict[str, Element] = {}
        for number, line in enumerate(lines):
            words = line.split()
            if not words or words[0][0] in ".*+" or number == 0:
                continue
            letter = words[0][0].lower()
            if letter == "x":
                count = next((i for i, w in enumerate(words) if "=" in w), len(words)) - 2
            else:
                count = _NODES.get(letter, 0)
            elements[words[0].lower()] = Element(words[0], tuple(words[1 : 1 + count]), number)
        return cls(lines, elements)

    @property
    def nodes(self) -> list[str]:
        found = dict.fromkeys(n for e in self.elements.values() for n in e.nodes)
        return [n for n in found if n.lower() not in ("0", "gnd")]

    def node(self, net: str) -> str:
        """The netlist node of a KiCad net name; KiCad puts a / before local names."""
        for candidate in (net, "/" + net.lstrip("/")):
            for node in self.nodes:
                if node == candidate or node.lower() == candidate.lower():
                    return node
        if net.lower() in ("0", "gnd"):
            return "0"
        raise OkmError(
            ErrorKind.NOT_FOUND, f"The netlist has no net {net}.", what="net", name=net,
            known=self.nodes[:50],
        )  # fmt: skip

    def element(self, reference: str) -> Element:
        """The element of a reference; KiCad adds the device letter when it is missing."""
        key = reference.lower()
        found = self.elements.get(key) or next(
            (e for name, e in self.elements.items() if name[1:] == key), None
        )
        if found is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The netlist has no element for {reference}.",
                what="reference",
                name=reference,
            )
        return found

    def with_value(self, reference: str, value: float) -> Netlist:
        element = self.element(reference)
        if element.name[0].lower() not in "rcl":
            raise invalid(
                f"Only resistors, capacitors and inductors can be swept, not {reference}.",
                "sweep.reference",
                "not_sweepable",
            )
        words = self.lines[element.line].split()
        words[3] = f"{value:.6g}"
        lines = [*self.lines]
        lines[element.line] = " ".join(words)
        return Netlist(lines, self.elements)

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"


# Probes -----------------------------------------------------------------------------------------

_PROBE = re.compile(r"^\s*([VIP])\(\s*([^()]+?)\s*\)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class Probe:
    label: str
    vector: str
    kind: str  # voltage, current, power
    save: str | None = None
    sign: float = 1.0


def probe(text: str, netlist: Netlist) -> Probe:
    found = _PROBE.match(text)
    if not found:
        raise invalid(
            f"{text!r} is not V(net), I(reference), I(reference:pin) or P(reference).",
            "probes",
            "bad_probe",
        )
    letter, target = found[1].upper(), found[2]
    if letter == "V":
        node = netlist.node(target)
        return Probe(f"V({target})", f"v({node})", "voltage")
    reference, _, pin = target.partition(":")
    element = netlist.element(reference)
    name, letter_of = element.name.lower(), element.name[0].lower()
    if letter == "P":
        return Probe(f"P({target})", f"@{name}[p]", "power", save=f"@{name}[p]")
    if letter_of not in "rclvi" or pin not in ("", "1", "2"):
        raise invalid(
            f"Currents can be probed on two-pin elements only, not {target}.", "probes", "bad_probe"
        )
    sign = -1.0 if pin == "2" else 1.0
    if letter_of == "v":
        return Probe(f"I({target})", f"i({name})", "current", sign=sign)
    return Probe(f"I({target})", f"@{name}[i]", "current", save=f"@{name}[i]", sign=sign)


# Untrusted netlists -----------------------------------------------------------------------------

#: Commands of ngspice's control language that reach files or the shell. Outside a .control block
#: they mean nothing, so a netlist that holds one is refused anyway.
_BLOCKED = ("shell", "source", "write", "wrdata", "wrs2p", "setcs", "save")
_INCLUDES = (".include", ".inc", ".lib")
MAX_INCLUDES = 200


def _logical_lines(text: str) -> list[tuple[str, str]]:
    """Each line with its continuations joined, both with and without a space between."""
    found: list[tuple[str, str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("+") and found:
            spaced, tight = found[-1]
            found[-1] = (f"{spaced} {line[1:].strip()}", tight + line[1:].strip())
        else:
            found.append((line, line))
    return found


def _blocked(reason: str, where: str) -> OkmError:
    return OkmError(
        ErrorKind.NOT_PERMITTED,
        f"{where} holds {reason}, which could run commands or write files, so it is not simulated.",
        reason="spice_control_blocked",
        file=where,
    )


def _include_path(words: list[str]) -> str | None:
    """The file of an .include or .lib line; a .lib with one word starts a library section."""
    head = words[0].lower()
    rest = [w.strip("\"'") for w in words[1:]]
    if head in (".include", ".inc") and rest:
        return rest[0]
    if head == ".lib" and len(rest) >= 2:
        return rest[0]
    return None


def kicad_model_folders(cli: str | None) -> list[Path]:
    """KiCad's own shared data, where its simulation models are, beside the kicad-cli in use."""
    if not cli:
        return []
    install = Path(os.path.realpath(cli)).parents[1]
    return [p for p in (install / "SharedSupport", install / "share" / "kicad") if p.is_dir()]


def scan_netlist(text: str, name: str, base: Path, allowed: Sequence[Path]) -> None:
    """Refuse a netlist, or a file it pulls in, that could reach ngspice's control language.

    Every ``.include`` and ``.lib`` file must lie inside one of ``allowed``.
    """
    roots = [Path(os.path.realpath(a)) for a in allowed]
    seen: set[Path] = set()
    queue: list[tuple[str, str, Path]] = [(text, name, base)]
    while queue:
        body, where, folder = queue.pop()
        for spaced, tight in _logical_lines(body):
            for line in {spaced.lower(), tight.lower()}:
                words = line.split()
                if not words:
                    continue
                if words[0].startswith((".control", ".endc")) or ".control" in line:
                    raise _blocked("a .control block", where)
                if words[0] in _BLOCKED or (words[0] == "set" and "sourcepath" in line):
                    raise _blocked(f"the command {words[0]}", where)
            words = spaced.split()
            if not words or words[0].lower() not in _INCLUDES:
                continue
            target = _include_path(words)
            if target is None:
                continue
            path = Path(os.path.realpath(folder / Path(target).expanduser()))
            if not any(path == r or r in path.parents for r in roots):
                raise OkmError(
                    ErrorKind.NOT_PERMITTED,
                    f"{where} includes {target}, which is outside the project and the allowed "
                    "folders.",
                    reason="include_outside_allowed",
                    file=where,
                    path=str(path),
                )
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            if len(seen) > MAX_INCLUDES:
                raise _blocked("too many included files", where)
            data = path.read_bytes()[: 64 * 1024 * 1024]
            queue.append((data.decode("utf-8", "replace"), str(path), path.parent))


# The deck ---------------------------------------------------------------------------------------

_SAFE_DIRECTIVE = re.compile(
    r"^\.(param|include|inc|lib|options|option|temp|ic|nodeset|func|model)\b"
)


def check_directive(line: str, field_name: str) -> str:
    """One SPICE line that cannot reach ngspice's control language or the shell."""
    text = line.strip()
    lowered = text.lower()
    if "\n" in line or "\r" in line or not _SAFE_DIRECTIVE.match(lowered):
        raise invalid(
            f"{text!r} is not one of .param, .include, .lib, .options, .temp, .ic, .nodeset, "
            ".func or .model.",
            field_name,
            "directive_not_allowed",
        )
    return text


def analysis_line(analysis: Mapping[str, Any]) -> str:
    kind = analysis["kind"]

    def need(*names: str) -> list[Any]:
        missing = [n for n in names if analysis.get(n) in (None, "")]
        if missing:
            raise invalid(f"A {kind} analysis needs {', '.join(missing)}.", "analysis", "missing")
        return [analysis[n] for n in names]

    def num(name: str) -> str:
        return f"{spice_number(analysis[name], f'analysis.{name}'):.9g}"

    match kind:
        case "op":
            return ".op"
        case "dc":
            (source,) = need("source", "start", "stop", "step")[:1]
            line = f".dc {source} {num('start')} {num('stop')} {num('step')}"
            if analysis.get("source2"):
                need("start2", "stop2", "step2")
                line += f" {analysis['source2']} {num('start2')} {num('stop2')} {num('step2')}"
            return line
        case "ac":
            need("points", "fstart", "fstop")
            scale = analysis.get("scale", "dec")
            return f".ac {scale} {int(analysis['points'])} {num('fstart')} {num('fstop')}"
        case "tran" | "fft":
            need("step", "stop")
            line = f".tran {num('step')} {num('stop')}"
            if analysis.get("start") is not None or analysis.get("max_step") is not None:
                line += f" {num('start') if analysis.get('start') is not None else 0}"
            if analysis.get("max_step") is not None:
                line += f" {num('max_step')}"
            return line
        case "pz":
            nodes = need("input_pos", "input_neg", "output_pos", "output_neg")
            transfer = analysis.get("transfer", "vol")
            find = analysis.get("find", "pz")
            return f".pz {' '.join(map(str, nodes))} {transfer} {find}"
        case "noise":
            output, source = need("output", "input_source")
            need("points", "fstart", "fstop")
            ref = f",{analysis['ref']}" if analysis.get("ref") else ""
            scale = analysis.get("scale", "dec")
            return (
                f".noise v({output}{ref}) {source} {scale} {int(analysis['points'])} "
                f"{num('fstart')} {num('fstop')}"
            )
        case "sp":
            need("points", "fstart", "fstop")
            scale = analysis.get("scale", "dec")
            return f".sp {scale} {int(analysis['points'])} {num('fstart')} {num('fstop')}"
        case "custom":
            (command,) = need("command")
            text = str(command).strip()
            if "\n" in text or not re.match(
                r"^\.(op|dc|ac|tran|pz|noise|sp|disto|tf|sens)\b", text
            ):
                raise invalid(
                    "A custom analysis is one analysis line, such as .tf v(out) vin.",
                    "analysis.command",
                    "directive_not_allowed",
                )
            return text
    raise invalid(f"Unknown analysis {kind}.", "analysis.kind")


def deck(
    netlist: Netlist,
    analysis: Mapping[str, Any],
    probes: Sequence[Probe],
    directives: Sequence[str],
    save: Mapping[str, bool],
) -> str:
    """The circuit: the netlist with the directives, the analysis and what to save."""
    body = [line for line in netlist.lines if line.strip().lower() != ".end"]
    body += list(directives)
    saves = [p.save for p in probes if p.save]
    body.append(analysis_line(analysis))
    if save.get("currents"):
        body.append(".options savecurrents")
    if saves:
        body.append(".save all " + " ".join(dict.fromkeys(saves)))
    return "\n".join([*body, ".end"]) + "\n"


def control(
    analysis: Mapping[str, Any],
    probes: Sequence[Probe],
    code_models: Sequence[Path],
    compatibility: str = "ngspice",
) -> str:
    """Our own control file. It loads the code models before the circuit, as spinit would, then
    runs the circuit and writes the probes to result.raw. The circuit file holds no commands."""
    vectors = " ".join(p.vector for p in probes)
    lines = ["* open-kicad-mcp control file", ".control"]
    if compatibility != "ngspice":
        lines.append(f"set ngbehavior={compatibility}")
    lines += [f"codemodel {path}" for path in code_models]
    lines += ["set filetype=ascii", "source circuit.cir", "run", f"write result.raw {vectors}"]
    if analysis["kind"] == "fft":
        window = analysis.get("window", "hanning")
        lines += [
            f"set specwindow={window}",
            f"linearize {vectors}",
            f"fft {vectors}",
            f"write spectrum.raw {vectors}",
        ]
    return "\n".join([*lines, "quit", ".endc", ".end"]) + "\n"


def code_models(program: str) -> list[Path]:
    """XSPICE code models of the ngspice that runs, from its own lib/ngspice folder only."""
    folder = Path(os.path.realpath(program)).parent.parent / "lib" / "ngspice"
    return sorted(folder.glob("*.cm")) if folder.is_dir() else []


def uses_xspice(netlist: Netlist) -> bool:
    return any(name.startswith("a") for name in netlist.elements)


# Running ngspice --------------------------------------------------------------------------------


def _platform_paths() -> list[str]:
    if sys.platform == "win32":
        return [r"C:\Spice64\bin\ngspice_con.exe", r"C:\Spice64\bin\ngspice.exe"]
    return ["/opt/homebrew/bin/ngspice", "/usr/local/bin/ngspice", "/usr/bin/ngspice"]


def locate_ngspice(env: Mapping[str, str] | None = None) -> str:
    """The ngspice program: OKM_NGSPICE, then PATH, then the usual places. Never installs it."""
    environ = os.environ if env is None else env
    configured = environ.get(NGSPICE_VARIABLE, "").strip()
    searched: list[str] = []
    if configured:
        searched.append(configured)
        candidates = [configured]
    else:
        searched.append("PATH:ngspice")
        on_path = environ.get("PATH") and shutil.which("ngspice", path=environ.get("PATH"))
        candidates = [on_path] if on_path else []
        searched += _platform_paths()
        candidates += _platform_paths()
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise OkmError(
        ErrorKind.EXTERNAL_TOOL_FAILED,
        "ngspice was not found. Install ngspice, or set OKM_NGSPICE to its path.",
        tool="ngspice",
        reason="ngspice_not_found",
        searched=searched,
    )


def scrubbed_env(folder: Path) -> dict[str, str]:
    """PATH, the locale and ngspice's own variables; home and temp in the run's private folder."""
    keep = {k: v for k in ("PATH", "LANG", "LC_ALL", *_NGSPICE_ENV) if (v := os.environ.get(k))}
    scripts = folder / "spice-scripts"
    scripts.mkdir(exist_ok=True)
    private = {"HOME": str(folder), "TMPDIR": str(folder), "TMP": str(folder), "TEMP": str(folder)}
    private["SPICE_SCRIPTS"] = str(scripts)
    if sys.platform == "win32":
        keep |= {k: v for k in ("SYSTEMROOT", "USERPROFILE") if (v := os.environ.get(k))}
    return keep | private


@dataclass(frozen=True)
class RunResult:
    exit_code: int | None
    log: str
    timed_out: bool


def _run(argv: Sequence[str], folder: Path, timeout_s: float) -> RunResult:
    log_path = folder / "ngspice.out"
    with log_path.open("wb") as out:
        try:
            process = subprocess.Popen(
                list(argv),
                cwd=folder,
                env=scrubbed_env(folder),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=sys.platform != "win32",
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        except OSError as exc:
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                f"ngspice could not be started: {exc.strerror}",
                tool="ngspice",
            ) from exc
        try:
            code: int | None = process.wait(timeout_s)
            timed_out = False
        except subprocess.TimeoutExpired:
            kill_tree(process)
            code, timed_out = None, True
        except BaseException:
            kill_tree(process)
            raise
    return RunResult(code, log_path.read_text("utf-8", "replace"), timed_out)


async def run_ngspice(
    program: str, circuit: str, control_text: str, folder: Path, timeout_s: float
) -> RunResult:
    """Run our control file in batch mode in ``folder``, which ngspice may write in.

    ``-n`` keeps every .spiceinit out, and the scrubbed environment every spinit.
    """
    (folder / "circuit.cir").write_text(circuit, "utf-8")
    (folder / "control.sp").write_text(control_text, "utf-8")
    argv = [program, "-b", "-n", "-o", "ngspice.log", "control.sp"]
    return await asyncio.to_thread(_run, argv, folder, timeout_s)


async def ngspice_version(program: str, folder: Path) -> str | None:
    result = await asyncio.to_thread(_run, [program, "-v"], folder, 20)
    found = re.search(r"ngspice-(\d+(?:\.\d+)?)", result.log)
    return found[1] if found else None


def check_run(result: RunResult, folder: Path, timeout_s: float) -> str:
    """The log, or the error of a run that failed."""
    log_file = folder / "ngspice.log"
    log = (log_file.read_text("utf-8", "replace") if log_file.exists() else "") + result.log
    tail = log[-4000:]
    if result.timed_out:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            f"ngspice did not finish within {timeout_s:g} s and was stopped.",
            tool="ngspice",
            reason="timeout",
            stderr_tail=tail,
        )
    if re.search(r"no convergence|timestep too small|singular matrix", log, re.IGNORECASE):
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            "ngspice found no solution.",
            tool="ngspice",
            reason="no_convergence",
            stderr_tail=tail,
        )
    if result.exit_code != 0 or not (folder / "result.raw").exists():
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            f"ngspice failed (exit code {result.exit_code}).",
            tool="ngspice",
            exit_code=result.exit_code,
            stderr_tail=tail,
        )
    return log


# Results ----------------------------------------------------------------------------------------


@dataclass
class Vector:
    name: str
    unit: str
    values: list[complex]


@dataclass
class Plot:
    name: str
    scale: Vector | None
    vectors: list[Vector]


def parse_raw(text: str) -> Plot:
    """An ASCII raw file as ngspice writes it."""
    lines = text.splitlines()
    header: dict[str, str] = {}
    index = 0
    variables: list[tuple[str, str]] = []
    while index < len(lines):
        line = lines[index]
        index += 1
        key, _, value = line.partition(":")
        key = key.strip().lower()
        if key == "variables":
            count = int(header.get("no. variables", "0"))
            for _ in range(count):
                words = lines[index].split()
                variables.append((words[1], words[2] if len(words) > 2 else ""))
                index += 1
        elif key == "values":
            break
        else:
            header[key] = value.strip()
    complex_data = "complex" in header.get("flags", "").lower()
    columns: list[list[complex]] = [[] for _ in variables]
    numbers = " ".join(lines[index:]).split()
    width = len(variables) + 1
    for start in range(0, len(numbers) - width + 1, width):
        for column, word in enumerate(numbers[start + 1 : start + width]):
            if complex_data:
                real, _, imag = word.partition(",")
                columns[column].append(complex(float(real), float(imag or 0)))
            else:
                columns[column].append(complex(float(word), 0))
    vectors = [Vector(n, t, c) for (n, t), c in zip(variables, columns, strict=True)]
    return Plot(header.get("plotname", ""), None, vectors)


def with_scale(plot: Plot, count: int) -> Plot:
    """The plot with its scale apart, when it has one vector more than the ``count`` asked for."""
    if plot.scale is None and len(plot.vectors) == count + 1:
        return Plot(plot.name, plot.vectors[0], plot.vectors[1:])
    if len(plot.vectors) != count:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            "ngspice wrote other vectors than were asked for.",
            tool="ngspice",
            got=[v.name for v in plot.vectors],
        )
    return plot


UNITS = {"voltage": "V", "current": "A", "power": "W", "time": "s", "frequency": "Hz"}


def real_values(values: Sequence[complex]) -> list[float]:
    """Real values; complex ones are given by magnitude."""
    if any(v.imag for v in values):
        return [abs(v) for v in values]
    return [v.real for v in values]


def decimate(x: Sequence[float], y: Sequence[float], limit: int) -> tuple[list[float], list[float]]:
    """At most ``limit`` points, keeping each bucket's minimum and maximum (and so the peaks)."""
    if len(y) <= limit:
        return list(x), list(y)
    buckets = max(1, limit // 2)
    size = len(y) / buckets
    xs: list[float] = []
    ys: list[float] = []
    for b in range(buckets):
        start, stop = int(b * size), max(int((b + 1) * size), int(b * size) + 1)
        part = range(start, min(stop, len(y)))
        low = min(part, key=lambda i: y[i])
        high = max(part, key=lambda i: y[i])
        for i in sorted({low, high}):
            xs.append(x[i])
            ys.append(y[i])
    return xs, ys


# Measurements -----------------------------------------------------------------------------------


def _window(
    x: Sequence[float], y: Sequence[float], start: float | None, stop: float | None
) -> tuple[list[float], list[float]]:
    pairs = [
        (a, b)
        for a, b in zip(x, y, strict=True)
        if (start is None or a >= start) and (stop is None or a <= stop)
    ]
    if len(pairs) < 1:
        raise invalid("The measurement window holds no points.", "measurements", "empty_window")
    return [a for a, _ in pairs], [b for _, b in pairs]


def _integral(x: Sequence[float], y: Sequence[float]) -> float:
    return sum((x[i + 1] - x[i]) * (y[i + 1] + y[i]) / 2 for i in range(len(x) - 1))


def interpolate(x: Sequence[float], y: Sequence[float], at: float) -> float:
    if not x[0] <= at <= x[-1]:
        raise invalid(f"{at:g} is outside the run.", "measurements", "outside_run")
    for i in range(len(x) - 1):
        if x[i] <= at <= x[i + 1]:
            span = x[i + 1] - x[i]
            return y[i] if span == 0 else y[i] + (y[i + 1] - y[i]) * (at - x[i]) / span
    return y[-1]


def measure(
    kind: str,
    x: Sequence[float],
    y: Sequence[float],
    *,
    start: float | None = None,
    stop: float | None = None,
    at: float | None = None,
    fundamental: float | None = None,
) -> dict[str, Any]:
    """One measurement on a vector (A-INV-SCH-05)."""
    if kind == "value_at":
        if at is None:
            raise invalid("value_at needs at.", "measurements.at", "missing")
        return {"value": interpolate(x, y, at)}
    xs, ys = _window(x, y, start, stop)
    span = xs[-1] - xs[0]
    match kind:
        case "min":
            return {"value": min(ys)}
        case "max":
            return {"value": max(ys)}
        case "pp":
            return {"value": max(ys) - min(ys)}
        case "integral":
            return {"value": _integral(xs, ys)}
        case "avg":
            return {"value": _integral(xs, ys) / span if span else ys[0]}
        case "rms":
            square = _integral(xs, [v * v for v in ys])
            return {"value": math.sqrt(square / span) if span else abs(ys[0])}
        case "fourier":
            if not fundamental or fundamental <= 0:
                raise invalid("fourier needs fundamental.", "measurements.fundamental", "missing")
            harmonics = []
            for n in range(1, 10):
                total = sum(
                    (xs[i + 1] - xs[i])
                    * (ys[i] * cmath.exp(-2j * math.pi * n * fundamental * xs[i]))
                    for i in range(len(xs) - 1)
                )
                harmonics.append(2 * abs(total) / span if span else 0.0)
            distortion = math.sqrt(sum(h * h for h in harmonics[1:])) / harmonics[0]
            return {"value": harmonics[0], "harmonics": harmonics, "thd": distortion}
    raise invalid(f"Unknown measurement {kind}.", "measurements.kind")


def sweep_values(
    values: Iterable[float | str] | None,
    series: str | None,
    low: float | str | None,
    high: float | str | None,
) -> list[float]:
    if values is not None:
        return [spice_number(v, "sweep.values") for v in values]
    if series is None or low is None or high is None:
        raise invalid("A sweep needs values, or e_series with min and max.", "sweep", "missing")
    if series not in E_SERIES:
        raise invalid(f"Unknown series {series}.", "sweep.e_series")
    a, b = spice_number(low, "sweep.min"), spice_number(high, "sweep.max")
    found: list[float] = []
    for decade in range(math.floor(math.log10(a)) - 3, math.ceil(math.log10(b)) + 1):
        for mantissa in E_SERIES[series]:
            value = float(f"{mantissa * 10.0 ** (decade - 2):.6g}")
            if a * (1 - 1e-9) <= value <= b * (1 + 1e-9):
                found.append(value)
    if not found or len(found) > 200:
        raise invalid("The sweep range gives no values, or more than 200.", "sweep", "range")
    return sorted(set(found))


def write_csv(
    path: Path, scale: str, x: Sequence[float], columns: Mapping[str, Sequence[float]]
) -> None:
    names = [scale, *columns]
    rows = [",".join(names)]
    for i, value in enumerate(x):
        rows.append(",".join([f"{value:.9g}", *(f"{c[i]:.9g}" for c in columns.values())]))
    path.write_text("\n".join(rows) + "\n", "utf-8")


_COLOURS = ("#1f5fbf", "#c0392b", "#27884a", "#8e44ad", "#d68910", "#17a2b8")


def write_plot(
    path: Path,
    series: Mapping[str, tuple[Sequence[float], Sequence[float]]],
    *,
    x_log: bool = False,
    y_log: bool = False,
) -> None:
    """A plain line plot as PNG, drawn with Pillow."""
    from PIL import Image, ImageDraw

    width, height, margin = 900, 540, 60

    def scaled(values: Sequence[float], log: bool) -> list[float]:
        return [
            math.log10(v) if log and v > 0 else (v if not log else float("nan")) for v in values
        ]

    lines = {name: (scaled(x, x_log), scaled(y, y_log)) for name, (x, y) in series.items()}
    finite = [v for _, ys in lines.values() for v in ys if math.isfinite(v)]
    good_x = [v for xs, _ in lines.values() for v in xs if math.isfinite(v)]
    if not finite or not good_x:
        raise invalid("There is nothing to plot.", "plot", "empty")
    x0, x1 = min(good_x), max(good_x)
    y0, y1 = min(finite), max(finite)
    x1, y1 = (x1 if x1 > x0 else x0 + 1), (y1 if y1 > y0 else y0 + 1)
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((margin, margin // 2, width - margin // 2, height - margin), outline="#444444")

    def point(a: float, b: float) -> tuple[float, float]:
        px = margin + (a - x0) / (x1 - x0) * (width - 1.5 * margin)
        py = height - margin - (b - y0) / (y1 - y0) * (height - 1.5 * margin)
        return px, py

    for number, (name, (xs, ys)) in enumerate(lines.items()):
        colour = _COLOURS[number % len(_COLOURS)]
        points = [point(a, b) for a, b in zip(xs, ys, strict=True) if math.isfinite(a + b)]
        if len(points) > 1:
            draw.line(points, fill=colour, width=2)
        draw.text((margin + 8, margin // 2 + 6 + 14 * number), name, fill=colour)
    grey = "#444444"
    lowest, highest = min(finite), max(finite)
    draw.text((margin, height - margin + 8), f"{x0:.4g}", fill=grey)
    draw.text((width - margin * 2, height - margin + 8), f"{x1:.4g}", fill=grey)
    draw.text((4, margin // 2), f"{highest:.4g}", fill=grey)
    draw.text((4, height - margin - 12), f"{lowest:.4g}", fill=grey)
    image.save(path, "PNG")
