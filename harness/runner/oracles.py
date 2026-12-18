# SPDX-License-Identifier: Apache-2.0
"""kicad-cli as an oracle: what KiCad itself makes of the files a step wrote."""

from __future__ import annotations

import csv
import io
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from open_kicad_mcp.kicad.cli import CliRunner, Output, run_drc, run_erc
from open_kicad_mcp.kicad.sexpr import parse

Netlist = frozenset[tuple[str, frozenset[tuple[str, str]]]]


def flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    """Dotted leaf paths. Empty containers count as leaves."""
    if isinstance(value, dict) and value:
        items: Iterable[tuple[Any, Any]] = value.items()
    elif isinstance(value, list) and value:
        items = enumerate(value)
    else:
        return {prefix: value}
    result: dict[str, Any] = {}
    for key, item in items:
        result |= flatten(item, f"{prefix}.{key}" if prefix else str(key))
    return result


def normalise_net(name: str) -> str:
    """Names that KiCad derives from a pin carry no meaning of their own."""
    bare = name.rsplit("/", 1)[-1]
    return "" if bare.startswith(("Net-(", "unconnected-(", "no_connect_")) else bare


def netlist_sets(data: bytes | str) -> Netlist:
    """Each net as its name and the set of its pins; derived names are left blank."""
    nets = parse(data).root.find("nets")
    result = set()
    for net in nets.find_all("net") if nets is not None else ():
        nodes = frozenset(
            (n.value_of("ref") or "", n.value_of("pin") or "") for n in net.find_all("node")
        )
        result.add((normalise_net(net.value_of("name") or ""), nodes))
    return frozenset(result)


def bom_rows(data: bytes | str) -> Counter[tuple[str, ...]]:
    text = data.decode("utf-8") if isinstance(data, bytes) else data
    return Counter(tuple(cell.strip() for cell in row) for row in csv.reader(io.StringIO(text)))


class Oracles:
    """kicad-cli with a private environment and a timeout, one run at a time."""

    def __init__(self, cli: Path, env: Mapping[str, str], timeout_s: float = 60) -> None:
        self.runner = CliRunner(cli, timeout_s=timeout_s, concurrency=1, env=env)

    async def observe(self, oracle: str, path: Path) -> Any:
        """ERC or DRC violations counted by type, a netlist as sets, or BOM rows."""
        if oracle == "erc":
            report, _ = await run_erc(self.runner, path)
            return Counter(f"{v.severity} {v.rule}" for v in report.violations)
        if oracle == "drc":
            report, _ = await run_drc(self.runner, path)
            found = [*(report.violations or ()), *(report.unconnected_items or ())]
            return Counter(f"{v.severity} {v.rule}" for v in found)
        out = Output("out.txt")
        command = ["sch", "export", oracle, "-o", out, path]
        result = await self.runner.run(command)
        data = result.contents[out.name]
        return netlist_sets(data) if oracle == "netlist" else bom_rows(data)
