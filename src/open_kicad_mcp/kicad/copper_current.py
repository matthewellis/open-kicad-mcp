# SPDX-License-Identifier: Apache-2.0
"""DC resistance and sheet current density of one net's copper between two pads.

This module takes geometry, never a file: the zone fills, pads, vias and (optionally) tracks of
one net, and the copper layers with their thicknesses. ``board/current_geometry.py`` reads that
geometry from a board.

Model. Each copper layer is rasterised onto a square grid of cell size ``h`` and solved as a
resistor sheet: neighbouring cells are joined by the layer's sheet conductance. Layers are joined
only through vias, each a plated barrel, and through pads with a hole, which are one node on
every layer. Every pad of the net is one equipotential node. The source is held at 1 V and the
sink at 0 V; the current that flows gives the resistance, and scaling to the requested current
gives the density.

With numpy and scipy (the ``solver`` extra) the sheet is assembled with arrays and solved with a
sparse direct solver. Without them the same model runs in pure Python with a preconditioned
conjugate gradient, which is much slower and stops at a deadline.
"""

from __future__ import annotations

import importlib.util
import itertools
import math
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

#: Resistivity of copper at 20 °C, ohm metres.
RHO_CU = 1.72e-8
#: Relative tolerance of the pure-Python conjugate gradient.
CG_TOLERANCE = 1e-7
CG_MAX_ITERATIONS = 20_000

Point = tuple[float, float]
Polygon = Sequence[Point]

#: Whether the optional ``solver`` extra (numpy and scipy) is installed. Imported where used.
HAVE_SCIPY = all(importlib.util.find_spec(name) is not None for name in ("numpy", "scipy"))


class SolveTimeoutError(Exception):
    """The deadline passed before the solver finished."""


class GeometryError(Exception):
    """The pads given cannot be solved between. ``reason`` is a stable code."""

    def __init__(self, reason: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.reason = reason
        self.details = details


# Geometry ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Stack:
    """The copper layers, top to bottom, and what lies between them."""

    layers: tuple[str, ...]
    copper_um: tuple[float, ...]
    #: Dielectric thickness between consecutive copper layers, so one fewer than ``layers``.
    gaps_mm: tuple[float, ...]
    via_plating_um: float = 20.0

    def __post_init__(self) -> None:
        if len(self.copper_um) != len(self.layers) or len(self.gaps_mm) != len(self.layers) - 1:
            raise ValueError("a stack needs a thickness per layer and a gap between each pair")


@dataclass(frozen=True)
class Pad:
    """A pad of the net. ``shapes`` maps a copper layer to the polygons that make up its copper."""

    key: str
    shapes: dict[str, list[Polygon]]


@dataclass(frozen=True)
class Via:
    at: Point
    drill_mm: float
    layers: tuple[str, ...]


@dataclass
class NetCopper:
    """The copper of one net that can carry current."""

    net: str
    fills: dict[str, list[Polygon]] = field(default_factory=dict[str, list[Polygon]])
    tracks: dict[str, list[Polygon]] = field(default_factory=dict[str, list[Polygon]])
    pads: list[Pad] = field(default_factory=list[Pad])
    vias: list[Via] = field(default_factory=list[Via])


# Rasterising ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Grid:
    x0: float
    y0: float
    h: float
    nx: int
    ny: int

    @property
    def cells(self) -> int:
        return self.nx * self.ny

    def centre(self, i: int, j: int) -> Point:
        return self.x0 + (i + 0.5) * self.h, self.y0 + (j + 0.5) * self.h

    def cell_of(self, p: Point) -> tuple[int, int] | None:
        # Rounded division, then floor: a point on a cell edge goes where the quotient rounds.
        i, j = math.floor((p[0] - self.x0) / self.h), math.floor((p[1] - self.y0) / self.h)
        return (i, j) if 0 <= i < self.nx and 0 <= j < self.ny else None


def grid_around(polygons: Sequence[Polygon], h: float, margin: float = 1.0) -> Grid | None:
    xs = [p[0] for poly in polygons for p in poly]
    ys = [p[1] for poly in polygons for p in poly]
    if not xs:
        return None
    x0, y0 = min(xs) - margin, min(ys) - margin
    nx = int((max(xs) + margin - x0) / h) + 1
    ny = int((max(ys) + margin - y0) / h) + 1
    return Grid(x0, y0, h, nx, ny)


def spans(polygon: Polygon, grid: Grid) -> Iterator[tuple[int, int, int]]:
    """``(row, first, last)`` runs of cells whose centres are inside the polygon (even-odd).

    A stored zone fill is one ring with its holes joined to the edge by zero-width cuts, which the
    even-odd rule handles without help.
    """
    x0, y0, h, nx, ny = grid.x0, grid.y0, grid.h, grid.nx, grid.ny
    rows: dict[int, list[float]] = {}
    n = len(polygon)
    for k in range(n):
        (xa, ya), (xb, yb) = polygon[k], polygon[(k + 1) % n]
        if ya == yb:
            continue
        lo, hi = (ya, yb) if ya < yb else (yb, ya)
        first = max(0, math.ceil((lo - y0) / h - 0.5) - 1)
        last = min(ny - 1, math.floor((hi - y0) / h - 0.5) + 1)
        slope = (xb - xa) / (yb - ya)
        for j in range(first, last + 1):
            y = y0 + (j + 0.5) * h
            if (ya > y) != (yb > y):
                rows.setdefault(j, []).append(xa + (y - ya) * slope)
    for j, xs in rows.items():
        xs.sort()
        for a, b in zip(xs[0::2], xs[1::2], strict=False):
            i0 = max(0, math.ceil((a - x0) / h - 0.5))
            i1 = min(nx - 1, math.floor((b - x0) / h - 0.5))
            if i0 <= i1:
                yield j, i0, i1


def cells_of(polygons: Sequence[Polygon], grid: Grid) -> set[tuple[int, int]]:
    """The cells inside any of the polygons."""
    found: set[tuple[int, int]] = set()
    for poly in polygons:
        for j, i0, i1 in spans(poly, grid):
            found.update((i, j) for i in range(i0, i1 + 1))
    return found


# The sheet --------------------------------------------------------------------------------------


@dataclass
class Mesh:
    """The resistor network of one net on one grid."""

    stack: Stack
    grid: Grid
    #: Pad key -> node.
    pads: dict[str, int]
    pad_nodes: frozenset[int]
    nodes: int
    #: Copper cells per layer, pads included.
    cells: int
    #: Edges: node a, node b, conductance in siemens.
    ea: Any
    eb: Any
    eg: Any
    #: Layer index of each in-plane edge, -1 for a via barrel.
    elayer: Any
    #: (layer, j, i) -> node; an array with -1 for no copper when numpy is used, else a dict.
    node_of: Any
    vias_used: int
    vectorised: bool

    def sheet_conductance(self) -> list[float]:
        return [t * 1e-6 / RHO_CU for t in self.stack.copper_um]


def barrel_conductance(stack: Stack, drill_mm: float, top: int, bottom: int) -> float:
    """A via barrel between two copper layers, as a thin plated wall."""
    length_m = sum(stack.gaps_mm[top:bottom]) * 1e-3
    if length_m <= 0:
        return 1e9  # layers without a gap between them: a short
    return math.pi * drill_mm * 1e-3 * stack.via_plating_um * 1e-6 / (RHO_CU * length_m)


def build_mesh(
    copper: NetCopper,
    stack: Stack,
    h: float,
    *,
    terminals: Sequence[str],
    max_cells: int,
    vectorised: bool | None = None,
) -> Mesh:
    """Rasterise one net. ``terminals`` are the pad keys that must lie inside the grid."""
    use_np = HAVE_SCIPY if vectorised is None else vectorised and HAVE_SCIPY
    layers = stack.layers
    index = {name: k for k, name in enumerate(layers)}
    conductors = [
        *(p for name in layers for p in copper.fills.get(name, [])),
        *(p for name in layers for p in copper.tracks.get(name, [])),
    ]
    grid = grid_around(conductors, h)
    if grid is None:
        raise GeometryError("no_copper", f"Net {copper.net} has no zone fill to solve.")
    total = grid.cells * len(layers)
    if total > max_cells:
        raise GeometryError(
            "too_many_cells",
            f"Net {copper.net} needs {total} cells at a {h} mm grid, more than the limit of "
            f"{max_cells}.",
            cells=total,
            limit=max_cells,
        )
    sheets = [
        cells_of([*copper.fills.get(name, []), *copper.tracks.get(name, [])], grid)
        for name in layers
    ]
    pad_cells: list[tuple[str, list[tuple[int, int, int]]]] = []
    for pad in copper.pads:
        found = [
            (index[name], i, j)
            for name, polys in pad.shapes.items()
            if name in index
            for i, j in cells_of(polys, grid)
        ]
        pad_cells.append((pad.key, found))
    missing = [t for t in terminals if not any(k == t and c for k, c in pad_cells)]
    if missing:
        raise GeometryError(
            "pad_outside_copper",
            f"{', '.join(missing)} is outside the copper of net {copper.net}.",
            pads=missing,
        )
    if use_np:
        return _mesh_np(copper, stack, grid, sheets, pad_cells, index)
    return _mesh_py(copper, stack, grid, sheets, pad_cells, index)


def _via_edges(
    copper: NetCopper, stack: Stack, grid: Grid, index: dict[str, int], node: Any
) -> tuple[list[tuple[int, int, float]], int]:
    edges: list[tuple[int, int, float]] = []
    used = 0
    for via in copper.vias:
        cell = grid.cell_of(via.at)
        if cell is None:
            continue
        i, j = cell
        present = [
            (k, n)
            for k in sorted(index[name] for name in via.layers if name in index)
            if (n := int(node[k, j, i]) if not isinstance(node, dict) else node.get((k, j, i), -1))
            >= 0
        ]
        joined = False
        for (ka, na), (kb, nb) in itertools.pairwise(present):
            if na != nb:
                edges.append((na, nb, barrel_conductance(stack, via.drill_mm, ka, kb)))
                joined = True
        used += joined
    return edges, used


def _mesh_np(
    copper: NetCopper,
    stack: Stack,
    grid: Grid,
    sheets: list[set[tuple[int, int]]],
    pad_cells: list[tuple[str, list[tuple[int, int, int]]]],
    index: dict[str, int],
) -> Mesh:
    import numpy as np

    count = len(stack.layers)
    node = np.full((count, grid.ny, grid.nx), -1, dtype=np.int64)
    pads: dict[str, int] = {}
    nodes = 0
    for key, cells in pad_cells:
        if not cells:
            continue
        pid = pads.get(key)
        k, i, j = (np.array(v, dtype=np.int64) for v in zip(*cells, strict=True))
        free = node[k, j, i] < 0
        if pid is None:
            if not free.any():
                continue
            pid = pads[key] = nodes
            nodes += 1
        node[k[free], j[free], i[free]] = pid
    copper_mask = np.zeros_like(node, dtype=bool)
    for k, cells in enumerate(sheets):
        if cells:
            i, j = (np.array(v, dtype=np.int64) for v in zip(*cells, strict=True))
            copper_mask[k, j, i] = True
    fresh = copper_mask & (node < 0)
    found = int(fresh.sum())
    node[fresh] = np.arange(nodes, nodes + found)
    nodes += found
    g = [t * 1e-6 / RHO_CU for t in stack.copper_um]
    ea, eb, eg, el = [], [], [], []
    for k in range(count):
        for a, b in ((node[k, :, :-1], node[k, :, 1:]), (node[k, :-1, :], node[k, 1:, :])):
            ok = (a >= 0) & (b >= 0) & (a != b)
            ea.append(a[ok])
            eb.append(b[ok])
            eg.append(np.full(int(ok.sum()), g[k]))
            el.append(np.full(int(ok.sum()), k, dtype=np.int64))
    barrels, used = _via_edges(copper, stack, grid, index, node)
    if barrels:
        va, vb, vg = zip(*barrels, strict=True)
        ea.append(np.array(va, dtype=np.int64))
        eb.append(np.array(vb, dtype=np.int64))
        eg.append(np.array(vg, dtype=float))
        el.append(np.full(len(barrels), -1, dtype=np.int64))
    return Mesh(
        stack,
        grid,
        pads,
        frozenset(pads.values()),
        nodes,
        int((node >= 0).sum()),
        np.concatenate(ea),
        np.concatenate(eb),
        np.concatenate(eg),
        np.concatenate(el),
        node,
        used,
        True,
    )


def _mesh_py(
    copper: NetCopper,
    stack: Stack,
    grid: Grid,
    sheets: list[set[tuple[int, int]]],
    pad_cells: list[tuple[str, list[tuple[int, int, int]]]],
    index: dict[str, int],
) -> Mesh:
    node: dict[tuple[int, int, int], int] = {}
    pads: dict[str, int] = {}
    nodes = 0
    for key, cells in pad_cells:
        pid = pads.get(key)
        for k, i, j in cells:
            if (k, j, i) in node:
                continue
            if pid is None:
                pid = pads[key] = nodes
                nodes += 1
            node[k, j, i] = pid
    for k, cells in enumerate(sheets):
        for i, j in sorted(cells, key=lambda c: (c[1], c[0])):
            if (k, j, i) not in node:
                node[k, j, i] = nodes
                nodes += 1
    g = [t * 1e-6 / RHO_CU for t in stack.copper_um]
    ea: list[int] = []
    eb: list[int] = []
    eg: list[float] = []
    el: list[int] = []
    for (k, j, i), a in node.items():
        for b in (node.get((k, j, i + 1)), node.get((k, j + 1, i))):
            if b is not None and b != a:
                ea.append(a)
                eb.append(b)
                eg.append(g[k])
                el.append(k)
    barrels, used = _via_edges(copper, stack, grid, index, node)
    for a, b, c in barrels:
        ea.append(a)
        eb.append(b)
        eg.append(c)
        el.append(-1)
    return Mesh(
        stack,
        grid,
        pads,
        frozenset(pads.values()),
        nodes,
        len(node),
        ea,
        eb,
        eg,
        el,
        node,
        used,
        False,
    )


# Solving ----------------------------------------------------------------------------------------


@dataclass
class Solution:
    resistance_ohm: float
    #: Current at 1 V across the path, amps.
    current: float
    #: Node voltages at 1 V across the path.
    voltage: Any
    #: Layer -> share of the current leaving the source in that layer.
    share: dict[str, float]
    iterations: int
    solver: str
    seconds: float


def solve(mesh: Mesh, source: str, sink: str, *, deadline: float | None = None) -> Solution:
    """Hold ``source`` at 1 V and ``sink`` at 0 V and find the current."""
    src, snk = mesh.pads[source], mesh.pads[sink]
    if src == snk:
        raise GeometryError("same_node", f"{source} and {sink} are the same piece of copper.")
    started = time.monotonic()
    if mesh.vectorised:
        x, iterations, solver = _solve_np(mesh, src, snk)
    else:
        x, iterations, solver = _solve_py(mesh, src, snk, deadline)
    current = 0.0
    share = dict.fromkeys(mesh.stack.layers, 0.0)
    for a, b, c, k in _edges_at(mesh, src):
        other = b if a == src else a
        flow = c * (x[src] - x[other])
        current += flow
        if k >= 0:
            share[mesh.stack.layers[k]] += abs(flow)
    if current <= 0:
        raise GeometryError(
            "not_connected",
            f"No current flows from {source} to {sink}: they are not joined by the net's copper.",
            pads=[source, sink],
        )
    return Solution(
        1 / current,
        current,
        x,
        {name: v / current for name, v in share.items()},
        iterations,
        solver,
        time.monotonic() - started,
    )


def _edges_at(mesh: Mesh, n: int) -> Iterator[tuple[int, int, float, int]]:
    if mesh.vectorised:
        hit = (mesh.ea == n) | (mesh.eb == n)
        yield from zip(
            mesh.ea[hit].tolist(),
            mesh.eb[hit].tolist(),
            mesh.eg[hit].tolist(),
            mesh.elayer[hit].tolist(),
            strict=True,
        )
    else:
        for a, b, c, k in zip(mesh.ea, mesh.eb, mesh.eg, mesh.elayer, strict=True):
            if a == n or b == n:
                yield a, b, c, k


def _solve_np(mesh: Mesh, src: int, snk: int) -> tuple[Any, int, str]:
    import numpy as np
    from scipy.sparse import coo_matrix, csr_matrix
    from scipy.sparse.csgraph import connected_components
    from scipy.sparse.linalg import spsolve

    n = mesh.nodes
    adjacency = coo_matrix((mesh.eg, (mesh.ea, mesh.eb)), shape=(n, n)).tocsr()
    adjacency = csr_matrix(adjacency + adjacency.T)
    _, labels = connected_components(adjacency, directed=False)
    if labels[src] != labels[snk]:
        raise GeometryError("not_connected", "The source and sink are not joined by copper.")
    keep = np.flatnonzero(labels == labels[src])
    free = keep[(keep != src) & (keep != snk)]
    x = np.zeros(n)
    x[src] = 1.0
    if free.size:
        degree = np.asarray(adjacency.sum(axis=1)).ravel()
        sub = adjacency[free][:, free]
        laplacian = (
            csr_matrix(coo_matrix((degree[free], (np.arange(free.size), np.arange(free.size)))))
            - sub
        )
        rhs = np.asarray(adjacency[free][:, [src]].todense()).ravel()
        x[free] = np.asarray(spsolve(laplacian.tocsc(), rhs), dtype=float).ravel()
    return x, 0, "scipy_direct"


def _solve_py(mesh: Mesh, src: int, snk: int, deadline: float | None) -> tuple[Any, int, str]:
    n = mesh.nodes
    ea, eb, eg = mesh.ea, mesh.eb, mesh.eg
    neighbours: list[list[int]] = [[] for _ in range(n)]
    for a, b in zip(ea, eb, strict=True):
        neighbours[a].append(b)
        neighbours[b].append(a)
    seen = {src}
    todo = [src]
    while todo:
        for m in neighbours[todo.pop()]:
            if m not in seen:
                seen.add(m)
                todo.append(m)
    if snk not in seen:
        raise GeometryError("not_connected", "The source and sink are not joined by copper.")
    diag = [0.0] * n
    for a, b, c in zip(ea, eb, eg, strict=True):
        diag[a] += c
        diag[b] += c
    rhs = [0.0] * n
    for a, b, c in zip(ea, eb, eg, strict=True):
        if a == src:
            rhs[b] += c
        elif b == src:
            rhs[a] += c
    rhs[src] = rhs[snk] = 0.0

    def times(v: list[float]) -> list[float]:
        y = [0.0] * n
        for a, b, c in zip(ea, eb, eg, strict=True):
            d = c * (v[a] - v[b])
            y[a] += d
            y[b] -= d
        y[src] = y[snk] = 0.0
        return y

    x = [0.0] * n
    r = rhs[:]
    z = [ri / d if d else 0.0 for ri, d in zip(r, diag, strict=True)]
    p = z[:]
    rz = sum(a * b for a, b in zip(r, z, strict=True))
    r0 = math.sqrt(sum(a * a for a in r)) or 1.0
    iterations = 0
    while iterations < CG_MAX_ITERATIONS:
        if deadline is not None and time.monotonic() > deadline:
            raise SolveTimeoutError
        ap = times(p)
        pap = sum(a * b for a, b in zip(p, ap, strict=True))
        if pap <= 0:
            break
        alpha = rz / pap
        x = [xi + alpha * pi for xi, pi in zip(x, p, strict=True)]
        r = [ri - alpha * ai for ri, ai in zip(r, ap, strict=True)]
        iterations += 1
        if math.sqrt(sum(a * a for a in r)) < CG_TOLERANCE * r0:
            break
        z = [ri / d if d else 0.0 for ri, d in zip(r, diag, strict=True)]
        rz2 = sum(a * b for a, b in zip(r, z, strict=True))
        beta, rz = rz2 / rz, rz2
        p = [zi + beta * pi for zi, pi in zip(z, p, strict=True)]
    x[src], x[snk] = 1.0, 0.0
    return x, iterations, "python_cg"


# Density ----------------------------------------------------------------------------------------


@dataclass
class Peak:
    a_per_mm: float
    at: Point | None


@dataclass
class Density:
    """Sheet current density in A per mm of width, at the requested current."""

    #: Layer -> the highest density away from every pad of the net, and where.
    peaks: dict[str, Peak]
    #: Per layer, a row-major ``ny`` by ``nx`` grid of densities; None where there is no copper.
    field: list[Any]


def density(mesh: Mesh, solution: Solution, amps: float) -> Density:
    """Cell-centred density: the mean of the two one-sided gradients in x and in y."""
    scale = amps / solution.current
    if mesh.vectorised:
        return _density_np(mesh, solution, scale)
    return _density_py(mesh, solution, scale)


def _density_np(mesh: Mesh, solution: Solution, scale: float) -> Density:
    import numpy as np

    grid, node, x = mesh.grid, mesh.node_of, np.asarray(solution.voltage)
    g = mesh.sheet_conductance()
    pad_ids = np.array(sorted(mesh.pad_nodes), dtype=np.int64)
    peaks: dict[str, Peak] = {}
    fields: list[Any] = []
    for k, name in enumerate(mesh.stack.layers):
        ids = node[k]
        has = ids >= 0
        v = np.where(has, x[np.where(has, ids, 0)], 0.0)
        pad = np.isin(ids, pad_ids) & has

        def gradient(axis: int, v: Any = v, has: Any = has) -> Any:
            total = np.zeros_like(v)
            a = [slice(None), slice(None)]
            b = [slice(None), slice(None)]
            a[axis], b[axis] = slice(None, -1), slice(1, None)
            both = has[tuple(a)] & has[tuple(b)]
            step = np.where(both, np.abs(v[tuple(a)] - v[tuple(b)]), 0.0)
            total[tuple(a)] += step
            total[tuple(b)] += step
            return total / 2

        value = np.hypot(gradient(1), gradient(0)) * g[k] / grid.h * scale
        near = pad.copy()
        near[:, :-1] |= pad[:, 1:]
        near[:, 1:] |= pad[:, :-1]
        near[:-1, :] |= pad[1:, :]
        near[1:, :] |= pad[:-1, :]
        candidates = np.where(has & ~near, value, -1.0)
        best = int(np.argmax(candidates))
        j, i = divmod(best, grid.nx)
        top = float(candidates.flat[best])
        peaks[name] = Peak(top, grid.centre(i, j)) if top > 0 else Peak(0.0, None)
        fields.append(np.where(has, value, np.nan))
    return Density(peaks, fields)


def _density_py(mesh: Mesh, solution: Solution, scale: float) -> Density:
    grid, node, x = mesh.grid, mesh.node_of, solution.voltage
    g = mesh.sheet_conductance()
    pads = mesh.pad_nodes
    peaks = {name: Peak(0.0, None) for name in mesh.stack.layers}
    fields: list[Any] = [[[None] * grid.nx for _ in range(grid.ny)] for _ in mesh.stack.layers]
    names = mesh.stack.layers
    for (k, j, i), n in node.items():
        around = [node.get((k, j + dj, i + di)) for di, dj in ((1, 0), (-1, 0), (0, 1), (0, -1))]
        jx = sum(abs(x[n] - x[m]) for m in around[:2] if m is not None) / 2
        jy = sum(abs(x[n] - x[m]) for m in around[2:] if m is not None) / 2
        value = math.hypot(jx, jy) * g[k] / grid.h * scale
        fields[k][j][i] = value
        if n in pads or any(m in pads for m in around if m is not None):
            continue
        if value > peaks[names[k]].a_per_mm:
            peaks[names[k]] = Peak(value, grid.centre(i, j))
    return Density(peaks, fields)
