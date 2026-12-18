# SPDX-License-Identifier: Apache-2.0
"""A stand-in for ngspice, for tests on machines without it. It simulates nothing.

It answers ``-v``. In batch mode it reads the control file it is given, and the circuit that the
control file sources, and writes the vectors that the ``write`` lines ask for, from ``data.json``
beside it. Each circuit is kept as ``seen-<n>.cir``, the control file as ``control-<n>.sp``, and
the environment and arguments as ``env-<n>.json`` and ``argv-<n>.json``.
``data.json`` may say ``"mode": "hang" | "fail" | "noconv"``, and ``"scale_by"``, a reference
whose value in the deck divides every vector, so that a sweep changes the results.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    if sys.argv[1:] == ["-v"]:
        print("******\n** ngspice-42 : Circuit level simulation program\n******")  # noqa: T201 - a fake program
        return 0
    data = json.loads((HERE / "data.json").read_text())
    control = Path(sys.argv[-1]).read_text()
    sourced = [line.split()[1] for line in control.splitlines() if line.startswith("source ")]
    deck = Path(sourced[0]).read_text()
    number = len(list(HERE.glob("seen-*.cir")))
    (HERE / f"seen-{number}.cir").write_text(deck)
    (HERE / f"control-{number}.sp").write_text(control)
    (HERE / f"env-{number}.json").write_text(json.dumps(dict(os.environ)))
    (HERE / f"argv-{number}.json").write_text(json.dumps(sys.argv))
    log = Path(sys.argv[sys.argv.index("-o") + 1])
    mode = data.get("mode")
    if mode == "hang":
        (HERE / "pid").write_text(str(os.getpid()))
        time.sleep(600)
    if mode == "fail":
        log.write_text("Error: unknown subckt: XU9\n")
        return 1
    if mode == "noconv":
        log.write_text("Warning: singular matrix\ndoAnalyses: no convergence\n")
        return 0
    log.write_text("Note: fake run\n")
    divisor = 1.0
    if data.get("scale_by"):
        for line in deck.splitlines():
            words = line.split()
            if words and words[0].lower() == data["scale_by"].lower():
                divisor = float(words[3]) * 1e6
    writes = [line.split()[1:] for line in control.splitlines() if line.startswith("write ")]
    for name, *vectors in writes:
        scale = data.get("scale")
        names = ([data["scale_name"]] if scale else []) + vectors
        columns = ([scale] if scale else []) + [
            [v / divisor for v in data["vectors"][vector]] for vector in vectors
        ]
        points = len(columns[0])
        lines = [
            "Title: fake",
            f"Plotname: {data['plot']}",
            "Flags: real",
            f"No. Variables: {len(names)}",
            f"No. Points: {points}",
            "Variables:",
        ]
        lines += [
            f"\t{i}\t{n}\t{data.get('types', {}).get(n, 'voltage')}" for i, n in enumerate(names)
        ]
        lines.append("Values:")
        for p in range(points):
            lines.append(f" {p}\t{columns[0][p]:.12e}")
            lines += [f"\t{c[p]:.12e}" for c in columns[1:]]
        Path(name).write_text("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
