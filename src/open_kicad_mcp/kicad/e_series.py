# SPDX-License-Identifier: Apache-2.0
"""The IEC 60063 series of preferred values."""

from __future__ import annotations

_E24 = [10, 11, 12, 13, 15, 16, 18, 20, 22, 24, 27, 30, 33, 36, 39, 43, 47, 51, 56, 62, 68, 75]
_E24 += [82, 91]
# The published E192 values are the rounded powers, except 9.20.
_E192 = [920 if i == 185 else round(100 * 10 ** (i / 192)) for i in range(192)]
#: Each series as integers from 100 to 999.
E_SERIES = {f"E{24 // n}": [10 * v for v in _E24[::n]] for n in (24, 8, 4, 2, 1)}
E_SERIES |= {f"E{192 // n}": _E192[::n] for n in (4, 2, 1)}
