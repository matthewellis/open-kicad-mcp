# SPDX-License-Identifier: Apache-2.0
"""Searches over the values of the IEC 60063 series (A-CALC-04)."""

from __future__ import annotations

import heapq
import math
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator
from functools import partial
from itertools import product
from typing import Any, Literal

from open_kicad_mcp.kicad.e_series import E_SERIES


def values(series: str, low: int, high: int, exclude: list[float] | None = None) -> list[float]:
    """All values of the decades low to high, ascending."""
    found = [
        base * 10**d / 100 if d >= 0 else base / 10 ** (2 - d)
        for d in range(low, high + 1)
        for base in E_SERIES[series]
    ]
    banned = exclude or []
    return [v for v in found if not any(math.isclose(v, x, rel_tol=1e-9) for x in banned)]


def containing(value: float) -> list[str]:
    if value <= 0:
        return []
    mantissa = value / 10 ** (math.floor(math.log10(value) + 1e-12) - 2)
    return [
        name
        for name, bases in E_SERIES.items()
        if any(math.isclose(mantissa, base, rel_tol=1e-9) for base in bases)
    ]


def nearest(target: float, candidates: list[float]) -> dict[str, Any]:
    above, upto = bisect_left(candidates, target), bisect_right(candidates, target)
    lower = candidates[upto - 1] if upto else None
    upper = candidates[above] if above < len(candidates) else None
    bracket = [v for v in (lower, upper) if v is not None]
    value = min(bracket, key=lambda v: (abs(v - target), v))
    error = (value - target) / target * 100
    return {"value": value, "lower": lower, "upper": upper, "error_percent": error}


def _rank(value: float, target: float) -> float:
    """Relative error for ranking, rounded so that arithmetic noise does not order equals."""
    return round(abs(value - target) / target, 12)


def dividers(
    ratio: float, candidates: list[float], total_min: float, total_max: float, limit: int
) -> list[tuple[float, float]]:
    """The best (top, bottom) pairs for bottom/(top + bottom) = ratio."""
    found: list[tuple[float, float, float, float]] = []
    slack = 1e-12 * total_max
    for r1 in candidates:
        first = bisect_left(candidates, total_min - r1 - slack)
        last = bisect_right(candidates, total_max - r1 + slack)
        middle = bisect_left(candidates, r1 * ratio / (1 - ratio))
        # The error grows with the distance from the ideal r2, so near neighbours are enough.
        near = candidates[max(first, min(middle, last) - limit) : min(last, middle + limit)]
        if middle < first:
            near += candidates[first : min(last, first + limit)]
        found.extend((_rank(r2 / (r1 + r2), ratio), r1 + r2, r1, r2) for r2 in near)
    return [(r1, r2) for _, _, r1, r2 in heapq.nsmallest(limit, set(found))]


# Combinations. A network is a value, or (operator, children) with the children sorted and
# never of the same operator, so that each circuit has one form.

Op = Literal["+", "∥"]
Network = Any
#: Most candidates to combine by number of parts, to stay well under 2 s; with more, only the
#: decades near the target are searched.
FULL_SEARCH = {1: 10_000, 2: 10_000, 3: 1000, 4: 400}


def _join(op: Op, a: float, b: float) -> float:
    return a + b if op == "+" else a * b / (a + b)


def _join_twice(outer: Op, a: float, inner: Op, b: float, value: float) -> float:
    return _join(outer, a, _join(inner, b, value))


def _rest(op: Op, target: float, a: float) -> float:
    """The value that gives the target when joined to a; 0 or infinity when out of reach."""
    if op == "+":
        return max(target - a, 0.0)
    return a * target / (a - target) if a > target else math.inf


def _network(op: Op, *children: Network) -> Network:
    flat: list[Network] = []
    for child in children:
        flat += child[1] if isinstance(child, tuple) and child[0] == op else [child]
    return op, sorted(flat, key=_leaves)


def _leaves(network: Network) -> list[float]:
    if not isinstance(network, tuple):
        return [network]
    return sorted(leaf for child in network[1] for leaf in _leaves(child))


def _topology(network: Network) -> str:
    if not isinstance(network, tuple):
        return "single"
    if any(isinstance(child, tuple) for child in network[1]):
        return "mixed"
    return "series" if network[0] == "+" else "parallel"


def _text(network: Network) -> str:
    if not isinstance(network, tuple):
        for unit, scale in (("M", 1e6), ("k", 1e3)):
            if network >= scale:
                return f"{network / scale:.6g}{unit}"
        return f"{network:.6g}"
    texts = [f"({_text(c)})" if isinstance(c, tuple) else _text(c) for c in network[1]]
    return f" {network[0]} ".join(texts)


class _Best:
    """The best solutions so far, each circuit once."""

    def __init__(self, target: float, limit: int, topologies: set[str]) -> None:
        self.target, self.limit = target, limit
        self.allowed = topologies | {"single"}
        self.found: dict[str, tuple[Any, ...]] = {}
        self.worst = math.inf

    def offer(self, value: float, network: Network) -> None:
        topology = _topology(network)
        text = _text(network)
        if topology not in self.allowed or text in self.found:
            return
        parts = _leaves(network)
        order = ["single", "series", "parallel", "mixed"].index(topology)
        key = (_rank(value, self.target), len(parts), order, parts, text)
        self.found[text] = (key, value, topology)
        if len(self.found) > self.limit:
            del self.found[max(self.found, key=lambda t: self.found[t][0])]
        if len(self.found) == self.limit:
            self.worst = max(entry[0][0] for entry in self.found.values())

    def near(
        self, ordered: list[float], wanted: float, join: Callable[[float], float]
    ) -> Iterator[int]:
        """Indices around ``wanted`` whose joined value could still enter the list.

        ``join`` is monotonic, so the error only grows on the way out from ``wanted``.
        """
        start = bisect_left(ordered, wanted)
        for indices in (range(start, len(ordered)), range(start - 1, -1, -1)):
            for index in indices:
                if _rank(join(ordered[index]), self.target) > self.worst:
                    break
                yield index

    def hopeless(self, op: Op, a: float, share: int = 1) -> bool:
        """Whether a already overshoots, when it supplies at least 1/share of the result."""
        if op == "+":
            return a * share > self.target * (1 + self.worst)
        return a < self.target * (1 - self.worst) * share


def combinations(
    target: float, candidates: list[float], max_parts: int, topologies: set[str], limit: int
) -> tuple[list[dict[str, Any]], bool]:
    """The best networks of 1 to ``max_parts`` values, and whether the search was narrowed.

    Every series-parallel network of up to 4 parts is a part or a pair joined to a smaller
    network, so each stage looks up the missing piece in a sorted list instead of enumerating.
    """
    narrowed = len(candidates) > FULL_SEARCH[max_parts]
    if narrowed:
        decade = math.floor(math.log10(target))
        near = [v for v in candidates if 10.0 ** (decade - 1) <= v < 10.0 ** (decade + 2)]
        narrowed, candidates = bool(near), near or candidates
    runs: list[tuple[set[str], tuple[Op, ...]]] = [(topologies, ("+", "∥"))]
    if "mixed" not in topologies:  # keep the operators apart, so that nothing mixed is built
        runs = [({t}, ("+",) if t == "series" else ("∥",)) for t in sorted(topologies)]
    merged: dict[str, tuple[Any, ...]] = {}
    for allowed, ops in runs:
        merged |= _search(target, candidates, max_parts, allowed, ops, limit)
    best = sorted(merged.values(), key=lambda entry: entry[0])[:limit]
    solutions = [
        {
            "parts": key[3],
            "topology": topology,
            "expression": key[4],
            "value": value,
            "error_percent": (value - target) / target * 100,
        }
        for key, value, topology in best
    ]
    return solutions, narrowed


def _search(
    target: float,
    candidates: list[float],
    max_parts: int,
    topologies: set[str],
    ops: tuple[Op, ...],
    limit: int,
) -> dict[str, tuple[Any, ...]]:
    best = _Best(target, limit, topologies)
    for value in candidates:
        best.offer(value, value)
    if max_parts >= 2:
        for op in ops:
            for a in candidates:
                join = partial(_join, op, a)
                for i in best.near(candidates, _rest(op, target, a), join):
                    best.offer(join(candidates[i]), _network(op, a, candidates[i]))
    # With more parts, a solution that is no better ranks lower: stop at a full exact list.
    if max_parts < 3 or best.worst == 0:
        return best.found

    pairs: list[tuple[float, Op, float, float]] = sorted(
        (_join(op, a, b), op, a, b)
        for op in ops
        for i, a in enumerate(candidates)
        for b in candidates[i:]
    )
    pair_values = [pair[0] for pair in pairs]
    for op in ops:
        for a in candidates:
            join = partial(_join, op, a)
            for i in best.near(pair_values, _rest(op, target, a), join):
                value, inner, b, c = pairs[i]
                best.offer(join(value), _network(op, a, _network(inner, b, c)))
    if max_parts < 4 or best.worst == 0:
        return best.found

    for op in ops:
        for a, first, b, c in pairs:  # two pairs; a is the one that supplies less
            if best.hopeless(op, a, 2):
                continue
            join = partial(_join, op, a)
            for i in best.near(pair_values, _rest(op, target, a), join):
                value, second, d, e = pairs[i]
                network = _network(op, _network(first, b, c), _network(second, d, e))
                best.offer(join(value), network)
        for a in candidates:  # one part, and three as one part and a pair
            if best.hopeless(op, a):
                continue
            rest = _rest(op, target, a)
            for inner, b in product(ops, candidates):
                join = partial(_join_twice, op, a, inner, b)
                for i in best.near(pair_values, _rest(inner, rest, b), join):
                    value, last, c, d = pairs[i]
                    network = _network(op, a, _network(inner, b, _network(last, c, d)))
                    best.offer(join(value), network)
    return best.found
