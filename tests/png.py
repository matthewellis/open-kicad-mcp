# SPDX-License-Identifier: Apache-2.0
"""A small PNG reader for pixel checks: 8-bit RGBA, not interlaced."""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass


@dataclass(frozen=True)
class Png:
    width: int
    height: int
    rows: list[bytes]

    def at(self, x: int, y: int) -> tuple[int, int, int, int]:
        r, g, b, a = self.rows[y][4 * x : 4 * x + 4]
        return r, g, b, a


def read_png(data: bytes) -> Png:
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    position, packed, size = 8, b"", (0, 0)
    while position < len(data):
        length, kind = struct.unpack_from(">I4s", data, position)
        chunk = data[position + 8 : position + 8 + length]
        if kind == b"IHDR":
            *size_, depth, colour, _, _, interlace = struct.unpack(">IIBBBBB", chunk)
            size = (size_[0], size_[1])
            assert (depth, colour, interlace) == (8, 6, 0)
        elif kind == b"IDAT":
            packed += chunk
        position += length + 12
    raw, (width, height) = zlib.decompress(packed), size
    stride, rows, previous = 4 * width, list[bytes](), bytearray(4 * width)
    for y in range(height):
        start = y * (stride + 1)
        method, row = raw[start], bytearray(raw[start + 1 : start + 1 + stride])
        if method:
            for i in range(stride):
                left = row[i - 4] if i >= 4 else 0
                up, corner = previous[i], previous[i - 4] if i >= 4 else 0
                if method == 4:
                    guess = left + up - corner
                    ranked = (abs(guess - left), abs(guess - up), abs(guess - corner))
                    add = (left, up, corner)[ranked.index(min(ranked))]
                else:
                    add = {1: left, 2: up, 3: (left + up) // 2}[method]
                row[i] = (row[i] + add) & 255
        rows.append(bytes(row))
        previous = row
    return Png(width, height, rows)
