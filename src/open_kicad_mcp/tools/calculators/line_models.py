# SPDX-License-Identifier: Apache-2.0
"""Quasi-static transmission-line models (A-CALC-03).

Plain functions over millimetres and ohms, with no knowledge of the tools. Each names its source.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

C0 = 299_792_458.0
MU0 = 4e-7 * math.pi
ETA0 = 376.730313668
DB_PER_NEPER = 20 / math.log(10)


@dataclass(frozen=True)
class Mode:
    """One propagating mode: its impedance and effective permittivity."""

    z: float
    er_eff: float


@dataclass(frozen=True)
class Coupled:
    single: Mode
    even: Mode
    odd: Mode


def _agm(a: float, b: float) -> float:
    while abs(a - b) > 1e-15 * a:
        a, b = (a + b) / 2, math.sqrt(a * b)
    return a


def k_ratio(k: float, k_prime: float) -> float:
    """K(k)/K(k'), from both moduli so that neither loses precision near 1."""
    return _agm(1, k) / _agm(1, k_prime)


def _sech(x: float) -> float:
    return 1 / math.cosh(x) if x < 700 else 0.0


# Microstrip: E. Hammerstad and O. Jensen, IEEE MTT-S Digest, 1980.


def _air_impedance(u: float) -> float:
    f = 6 + (2 * math.pi - 6) * math.exp(-((30.666 / u) ** 0.7528))
    return ETA0 / (2 * math.pi) * math.log(f / u + math.sqrt(1 + 4 / u**2))


def _filling(u: float, er: float) -> float:
    a = (
        1
        + math.log((u**4 + (u / 52) ** 2) / (u**4 + 0.432)) / 49
        + math.log(1 + (u / 18.1) ** 3) / 18.7
    )
    b = 0.564 * ((er - 0.9) / (er + 3)) ** 0.053
    return (er + 1) / 2 + (er - 1) / 2 * (1 + 10 / u) ** (-a * b)


def _thick_ratios(u: float, t: float, er: float) -> tuple[float, float]:
    """The width ratios u1 (air) and ur (dielectric) that stand for a strip of thickness t/h."""
    if t == 0:
        return u, u
    coth = 1 / math.tanh(math.sqrt(6.517 * u))
    air = t / math.pi * math.log(1 + 4 * math.e / (t * coth**2))
    return u + air, u + air * (1 + _sech(math.sqrt(er - 1))) / 2


def microstrip(w: float, h: float, t: float, er: float) -> Mode:
    u1, ur = _thick_ratios(w / h, t / h, er)
    er_eff = _filling(ur, er)
    z = _air_impedance(ur)
    return Mode(z / math.sqrt(er_eff), er_eff * (_air_impedance(u1) / z) ** 2)


def coupled_microstrip(w: float, s: float, h: float, t: float, er: float) -> Coupled:
    """M. Kirschning and R. H. Jansen, IEEE Trans. MTT-32, 1984 (static part)."""
    u, g = _thick_ratios(w / h, t / h, er)[1], s / h
    single = microstrip(u, 1, 0, er)
    mean = (er + 1) / 2

    v = u * (20 + g**2) / (10 + g**2) + g * math.exp(-g)
    even_er = _filling(v, er)
    ao = 0.7287 * (single.er_eff - mean) * (1 - math.exp(-0.179 * u))
    bo = 0.747 * er / (0.15 + er)
    co = bo - (bo - 0.207) * math.exp(-0.414 * u)
    do = 0.593 + 0.694 * math.exp(-0.562 * u)
    odd_er = (mean + ao - single.er_eff) * math.exp(-co * g**do) + single.er_eff

    def saturating(limit: float) -> float:
        return -math.log(g**-10 + limit**-10)  # ln(g^10 / (1 + (g/limit)^10))

    q1 = 0.8695 * u**0.194
    q2 = 1 + 0.7519 * g + 0.189 * g**2.31
    q3 = 0.1975 + (16.6 + (8.4 / g) ** 6) ** -0.387 + saturating(3.4) / 241
    q4 = 2 * q1 / q2 / (math.exp(-g) * u**q3 + (2 - math.exp(-g)) * u**-q3)
    q5 = 1.794 + 1.14 * math.log(1 + 0.638 / (g + 0.517 * g**2.43))
    q6 = 0.2305 + saturating(5.8) / 281.3 + math.log(1 + 0.598 * g**1.154) / 5.1
    q7 = (10 + 190 * g**2) / (1 + 82.3 * g**3)
    q8 = math.exp(-6.5 - 0.95 * math.log(g) - (g / 0.15) ** 5)
    q9 = math.log(q7) * (q8 + 1 / 16.5)
    q10 = (q2 * q4 - q5 * math.exp(math.log(u) * q6 * u**-q9)) / q2

    def impedance(er_mode: float, q: float) -> float:
        air = single.z * math.sqrt(single.er_eff)
        return air / math.sqrt(er_mode) / (1 - air / ETA0 * q)

    return Coupled(
        single, Mode(impedance(even_er, q4), even_er), Mode(impedance(odd_er, q10), odd_er)
    )


# Stripline between planes b apart.


def stripline(w: float, b: float, t: float, er: float) -> Mode:
    """S. B. Cohn, IRE Trans. MTT-2, 1954 (t = 0); H. A. Wheeler, IEEE Trans. MTT-26, 1978."""
    if t == 0:
        x = math.pi * w / (2 * b)
        return Mode(ETA0 / (4 * math.sqrt(er)) * k_ratio(_sech(x), math.tanh(x)), er)
    x = t / b
    m = 2 / (1 + 2 / 3 * x / (1 - x))
    correction = (x / (2 - x)) ** 2 + (0.0796 * x / (w / b + 1.1 * x)) ** m
    width = w / (b - t) + x / (math.pi * (1 - x)) * (1 - math.log(correction) / 2)
    p = 8 / (math.pi * width)
    z = ETA0 / (4 * math.pi * math.sqrt(er)) * math.log(1 + p / 2 * (p + math.sqrt(p**2 + 6.27)))
    return Mode(z, er)


def coupled_stripline(w: float, s: float, b: float, er: float) -> Coupled:
    """S. B. Cohn, IRE Trans. MTT-3, 1955. Zero thickness."""
    x, y = math.pi * w / (2 * b), math.pi * (w + s) / (2 * b)
    tx, ty, sx, sy = math.tanh(x), math.tanh(y), _sech(x), _sech(y)
    even = k_ratio(math.hypot(sx, tx * sy), tx * ty)
    odd = k_ratio(math.sqrt((sx - sy) * (sx + sy)) / ty, tx / ty)
    scale = ETA0 / (4 * math.sqrt(er))
    return Coupled(stripline(w, b, 0, er), Mode(scale * even, er), Mode(scale * odd, er))


# Coplanar waveguide: C. P. Wen, IEEE Trans. MTT-17, 1969; G. Ghione and C. U. Naldi, IEEE
# Trans. MTT-35, 1987; forms as in R. N. Simons, Coplanar Waveguide Circuits, 2001.


def cpw(w: float, s: float, h: float, er: float, *, grounded: bool) -> Mode:
    total = w + 2 * s
    k = w / total
    air = k_ratio(k, math.sqrt((1 - k) * (1 + k)))
    x, y = math.pi * w / (4 * h), math.pi * total / (4 * h)
    if grounded:
        sx, sy, ty = _sech(x), _sech(y), math.tanh(y)
        below = k_ratio(math.tanh(x) / ty, math.sqrt((sx - sy) * (sx + sy)) / ty)
        er_eff = (air + er * below) / (air + below)
        return Mode(ETA0 / 2 / math.sqrt(er_eff) / (air + below), er_eff)
    # sinh(x)/sinh(y), without overflow
    k1 = math.exp(x - y) * math.expm1(-2 * x) / math.expm1(-2 * y)
    below = k_ratio(k1, math.sqrt((1 - k1) * (1 + k1)))
    er_eff = 1 + (er - 1) / 2 * below / air
    return Mode(ETA0 / 4 / math.sqrt(er_eff) / air, er_eff)


# Round conductors.


def coax(d: float, outer: float, er: float) -> Mode:
    """D. M. Pozar, Microwave Engineering, 4th ed., 2012."""
    return Mode(ETA0 / (2 * math.pi * math.sqrt(er)) * math.log(outer / d), er)


def twisted_pair(d: float, spacing: float, angle_deg: float, er: float) -> Mode:
    """P. Lefferson, IEEE Trans. PHP-7, 1971."""
    er_eff = 1 + (0.25 + 0.0004 * angle_deg**2) * (er - 1)
    return Mode(ETA0 / (math.pi * math.sqrt(er_eff)) * math.acosh(spacing / d), er_eff)


# Losses, in Np/m (Pozar). Lengths in mm, frequency in Hz.


def skin_depth_um(frequency: float, conductivity: float) -> float:
    return 1e6 / math.sqrt(math.pi * frequency * MU0 * conductivity)


def surface_resistance(frequency: float, conductivity: float, roughness_um: float) -> float:
    """Ohm per square, with Hammerstad and Bekkadal's roughness factor."""
    depth = skin_depth_um(frequency, conductivity)
    rough = 1 + 2 / math.pi * math.atan(1.4 * (roughness_um / depth) ** 2)
    return math.sqrt(math.pi * frequency * MU0 / conductivity) * rough


def dielectric_loss(mode: Mode, er: float, loss_tangent: float, frequency: float) -> float:
    k0 = 2 * math.pi * frequency / C0
    filled = 1.0 if mode.er_eff == er else (mode.er_eff - 1) / (er - 1) if er > 1 else 0.0
    return k0 * er * filled * loss_tangent / (2 * math.sqrt(mode.er_eff))


@dataclass(frozen=True)
class Waveguide:
    """The TE10 mode of a rectangular waveguide. The last four are None below cut-off."""

    cutoff: float
    impedance: float | None = None
    guide_wavelength_mm: float | None = None
    group_er: float | None = None
    conductor_loss: float | None = None
    dielectric_loss: float | None = None


def waveguide(
    a: float, b: float, er: float, frequency: float, loss_tangent: float, rs: float
) -> Waveguide:
    """D. M. Pozar, Microwave Engineering, section 3.3."""
    cutoff = C0 / (2 * a * 1e-3 * math.sqrt(er))
    if frequency <= cutoff:
        return Waveguide(cutoff)
    root = math.sqrt((1 - cutoff / frequency) * (1 + cutoff / frequency))
    k = 2 * math.pi * frequency * math.sqrt(er) / C0
    eta, am, bm = ETA0 / math.sqrt(er), a * 1e-3, b * 1e-3
    walls = (2 * bm * math.pi**2 + am**3 * k**2) / (am**3 * bm * k * root * k * eta)
    return Waveguide(
        cutoff,
        eta / root,
        2 * math.pi / (k * root) * 1e3,
        er / root**2,
        rs * walls,
        k * loss_tangent / (2 * root),
    )
