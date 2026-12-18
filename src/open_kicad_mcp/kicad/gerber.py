# SPDX-License-Identifier: Apache-2.0
"""Reads Gerber (RS-274X, X2), Excellon and Gerber job files, alone or as a set.

Spec: docs/spec/03-algorithms.md, A-GBR-01 to A-GBR-03.
"""

from __future__ import annotations

import json
import math
import re
import stat
import zipfile
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

from open_kicad_mcp.errors import ErrorKind, OkmError

from .gerber_geometry import (
    IDENTITY,
    Aperture,
    Attributes,
    Box,
    FabObject,
    IntPath,
    Paths,
    Point,
    Segment,
    apply,
    box_of,
    circle,
    clip,
    even_odd,
    image,
    join_boxes,
    multiply,
    rectangle,
    regular_polygon,
    rotation,
    signed_area,
    to_nm,
    union,
)

FileType = Literal["gerber_x2", "gerber_x1", "excellon", "gerber_job", "unknown"]
LayerSource = Literal["x2", "job_file", "filename", "content"]

INCH = 25.4
MAX_SIZE = 1e5  # mm; larger numbers can only be damage
MAX_OBJECTS = 2_000_000
MAX_FILE_BYTES = 256 * 1024**2
MAX_ARCHIVE_BYTES = 1024**3
MAX_ARCHIVE_ENTRIES = 1000


# --- Files -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Issue:
    code: str
    message: str
    line: int


@dataclass(frozen=True)
class NumberFormat:
    integer_digits: int | None = None
    decimal_digits: int | None = None
    #: Which zeros the file leaves out.
    zero_suppression: Literal["leading", "trailing", "none"] = "none"

    def read(self, text: str) -> float:
        if "." in text:
            return float(text)
        sign, digits = (-1 if text.startswith("-") else 1), text.lstrip("+-")
        if self.integer_digits is None or self.decimal_digits is None:
            raise ValueError("no number format")
        if self.zero_suppression == "trailing":
            digits = digits.ljust(self.integer_digits + self.decimal_digits, "0")
        return sign * int(digits) / 10**self.decimal_digits


@dataclass(frozen=True)
class Layer:
    """What a file is for. ``function`` uses the X2 ``.FileFunction`` vocabulary."""

    function: str | None = None
    source: LayerSource | None = None
    negative: bool = False
    kicad_layer: str | None = None

    @property
    def fields(self) -> list[str]:
        return (self.function or "").split(",")

    @property
    def group(self) -> str:
        """The kind of layer in one lower-case word; job files and X2 use different names."""
        name = self.fields[0].lower()
        return {"solderpaste": "paste", "plated": "drill", "nonplated": "drill",
                "mixedplating": "drill"}.get(name, name)  # fmt: skip

    @property
    def side(self) -> Literal["top", "bottom", "inner", "n/a"]:
        words = {f.lower() for f in self.fields[1:]}
        return (
            "top" if "top" in words else "bottom" if "bot" in words
            else "inner" if "inr" in words else "n/a"
        )  # fmt: skip

    @property
    def copper_number(self) -> int | None:
        match = re.fullmatch(r"L(\d+)", self.fields[1]) if len(self.fields) > 1 else None
        return int(match[1]) if match else None

    @property
    def pairing_key(self) -> str | None:
        """Equal for files that hold the same layer; None when the function does not tell."""
        if self.group in ("", "other"):
            return None
        if self.group == "copper":  # a bottom layer's number is not always known
            return f"copper {self.side} {self.copper_number if self.side == 'inner' else ''}"
        if self.group == "drill":
            return " ".join(self.fields[:3]).lower()
        return f"{self.group} {self.side}"


@dataclass(eq=False)
class FabFile:
    """One file of a set. ``path`` is a full path, or the entry name inside an archive."""

    path: str
    data: bytes
    type: FileType
    layer: Layer = field(default_factory=Layer)
    units: Literal["mm", "in"] | None = None
    format: NumberFormat = field(default_factory=NumberFormat)
    objects: list[FabObject] = field(default_factory=list[FabObject])
    #: By D-code, or by tool number for a drill file.
    apertures: dict[int, Aperture] = field(default_factory=dict[int, Aperture])
    uses: Counter[int] = field(default_factory=Counter[int])
    step_repeats: int = 0
    attributes: dict[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]])
    plated: dict[int, bool | None] = field(default_factory=dict[int, bool | None])
    warnings: list[Issue] = field(default_factory=list[Issue])
    error: Issue | None = None

    @property
    def name(self) -> str:
        return PurePosixPath(self.path.replace("\\", "/")).name

    @property
    def is_gerber(self) -> bool:
        return self.type in ("gerber_x1", "gerber_x2")

    @property
    def is_drill(self) -> bool:
        return self.type == "excellon"

    @cached_property
    def text(self) -> str:
        return self.data.decode("utf-8-sig", "replace")

    @cached_property
    def image(self) -> Paths:
        return image(self.objects)

    @cached_property
    def box(self) -> Box | None:
        """Extent of the dark image in mm."""
        dark = join_boxes(o.box for o in self.objects if o.dark)
        clear = join_boxes(o.box for o in self.objects if not o.dark)
        if dark is None or clear is None:
            return dark
        inside = (
            clear[0] > dark[0] and clear[1] > dark[1] and clear[2] < dark[2] and clear[3] < dark[3]
        )
        return dark if inside else box_of(self.image)

    def warn(self, code: str, message: str, line: int) -> None:
        if not any(w.code == code and w.message == message for w in self.warnings):
            self.warnings.append(Issue(code, message, line))


class _ParseError(Exception):
    def __init__(self, line: int, message: str) -> None:
        super().__init__(message)
        self.issue = Issue("parse_error", message, line)


# --- RS-274X ---------------------------------------------------------------------------------

_KNOWN_ATTRIBUTES = {
    "TF": {
        ".Part", ".FileFunction", ".FilePolarity", ".SameCoordinates", ".CreationDate",
        ".GenerationSoftware", ".ProjectId", ".MD5",
    },
    "TA": {".AperFunction", ".DrillTolerance", ".FlashText"},
    "TO": {
        ".N", ".P", ".C", ".CRot", ".CMfr", ".CMPN", ".CPkg", ".CMnt", ".CFtp", ".CPgN", ".CPgD",
        ".CHgt", ".CLbN", ".CLbD", ".CSup", ".CVal",
    },
}  # fmt: skip
_COMMAND = re.compile(r"%([^%]*)%|([^*%]+)\*|(\S)")
_WORD = re.compile(r"([GDMXYIJ])([+-]?[\d.]+)")


def _expression(text: str, variables: Mapping[int, float]) -> float:
    """An aperture macro expression: + - x / ( ) $n, with the usual precedence."""
    tokens = [*re.findall(r"\$\d+|\d+\.?\d*|\.\d+|\S", text), ""][::-1]

    def unit() -> float:
        token = tokens.pop()
        if token in ("+", "-"):
            return -unit() if token == "-" else unit()
        if token == "(":
            value = total()
            if tokens.pop() != ")":
                raise ValueError("a bracket is not closed")
            return value
        return variables.get(int(token[1:]), 0.0) if token.startswith("$") else float(token)

    def product() -> float:
        value = unit()
        while tokens[-1] in ("x", "X", "/"):
            value = value / unit() if tokens.pop() == "/" else value * unit()
        return value

    def total() -> float:
        value = product()
        while tokens[-1] in ("+", "-"):
            value = value + product() if tokens.pop() == "+" else value - product()
        return value

    result = total()
    if len(tokens) != 1:
        raise ValueError(f"unexpected {tokens[-1]!r} in an expression")
    return result


def _macro_primitive(code: str, v: list[float], unit: float) -> Paths:
    """The area of one macro primitive; ``v`` has no exposure value."""

    def turned(points: Iterable[Point], degrees: float) -> IntPath:
        matrix = rotation(degrees)
        path = to_nm(apply(matrix, (x * unit, y * unit)) for x, y in points)
        return path if signed_area(path) >= 0 else path[::-1]

    def disc(centre: Point, diameter: float, degrees: float) -> Paths:
        points = circle((centre[0] * unit, centre[1] * unit), diameter * unit)
        return [turned(((x / unit, y / unit) for x, y in points), degrees)] if points else []

    if code == "1":
        return disc((v[1], v[2]), v[0], v[3] if len(v) > 3 else 0.0)
    if code in ("2", "20"):
        width, x1, y1, x2, y2, turn = v
        length = math.hypot(x2 - x1, y2 - y1)
        if not length:
            return []
        nx, ny = (y1 - y2) / length * width / 2, (x2 - x1) / length * width / 2
        ends = ((x1 + nx, y1 + ny), (x1 - nx, y1 - ny), (x2 - nx, y2 - ny), (x2 + nx, y2 + ny))
        return [turned(ends, turn)]
    if code in ("21", "22"):
        w, h, x, y, turn = v
        return [turned(rectangle((x, y) if code == "21" else (x + w / 2, y + h / 2), w, h), turn)]
    if code == "4":
        flat = v[1:-1]
        if len(flat) != 2 * (int(v[0]) + 1):
            raise ValueError("the outline primitive has the wrong number of points")
        return even_odd([turned(zip(flat[::2], flat[1::2], strict=True), v[-1])])
    if code == "5":
        count, x, y, d, turn = v
        if not 3 <= count <= 1000:
            raise ValueError("the polygon primitive has a bad vertex count")
        return [turned(regular_polygon((x, y), d, int(count), 0), turn)]
    if code == "6":
        x, y, outer, ring, gap, rings, thickness, length, turn = v
        result: Paths = []
        for i in range(min(int(rings), 100)):
            d = outer - 2 * i * (ring + gap)
            if d > 0:
                hole = disc((x, y), max(0.0, d - 2 * ring), turn)
                result += clip("difference", disc((x, y), d, turn), hole)
        for w, h in ((length, thickness), (thickness, length)):
            result.append(turned(rectangle((x, y), w, h), turn))
        return result
    if code == "7":
        x, y, outer, inner, gap, turn = v
        bars = [rectangle((x, y), gap, 2 * outer), rectangle((x, y), 2 * outer, gap)]
        cut = [*disc((x, y), inner, turn), *(turned(b, turn) for b in bars if gap > 0)]
        return clip("difference", disc((x, y), outer, turn), cut)
    raise ValueError(f"unknown macro primitive {code}")


def _macro_shape(
    blocks: Sequence[str], params: Sequence[float], unit: float, warn: Callable[[str], None]
) -> Paths:
    variables = dict(enumerate(params, 1))
    shape: Paths = []
    for block in blocks:
        if block.startswith("0"):  # a comment
            continue
        if match := re.fullmatch(r"\$(\d+)=(.+)", block):
            variables[int(match[1])] = _expression(match[2], variables)
            continue
        code, *texts = block.split(",")
        values = [_expression(t, variables) for t in texts]
        if not all(abs(v) < MAX_SIZE for v in values):
            raise ValueError("a macro value is out of range")
        if code in ("2", "22", "6"):
            warn(f"Macro primitive {code} is deprecated.")
        lit = code in ("6", "7") or values.pop(0) != 0
        part = _macro_primitive(code, values, unit)
        shape = union(shape + part) if lit else clip("difference", shape, part)
    return shape


class _GerberParser:
    def __init__(self, file: FabFile) -> None:
        self.file = file
        self.line = 1
        self.unit: float | None = None
        self.formats: dict[str, NumberFormat] = {}
        self.incremental = False
        self.point: Point = (0.0, 0.0)
        self.aperture: Aperture | None = None
        self.mode = 1
        self.single_quadrant = False
        self.operation = 2
        self.dark = True
        self.mirror, self.angle, self.scale = "N", 0.0, 1.0
        self.matrix = IDENTITY
        self.region: list[list[Segment]] | None = None
        self.region_line = 0
        self.macros: dict[str, list[str]] = {}
        self.aperture_attributes: Attributes = {}
        self.object_attributes: Attributes = {}
        #: Open step-and-repeats and block apertures, innermost last, with what encloses them.
        self.frames: list[tuple[str, tuple[float, ...], list[FabObject], Counter[int]]] = []
        self.sink, self.uses = file.objects, file.uses
        self.total = 0
        self.legacy: dict[str, tuple[float, float]] = {}
        self.done = False

    def fail(self, message: str) -> _ParseError:
        return _ParseError(self.line, message)

    def warn(self, code: str, message: str) -> None:
        self.file.warn(code, message, self.line)

    def deprecated(self, name: str) -> None:
        self.warn("deprecated_command", f"{name} is deprecated.")

    def run(self) -> None:
        text, counted = self.file.text, 0
        for match in _COMMAND.finditer(text):
            start = match.end() - len(match[0].lstrip())
            self.line += text.count("\n", counted, start)
            counted = start
            if self.done:
                break
            if match[3]:
                self.warn("stray_text", "Text outside a command was ignored.")
            elif match[1] is not None:
                blocks = [re.sub(r"[\r\n]", "", b) for b in match[1].split("*")]
                self.extended([b for b in blocks if b.strip()])
            else:
                self.word(re.sub(r"[\r\n]", "", match[2]).strip())
        if not self.done:
            self.warn("missing_end", "The file does not end with M02.")
        if self.region is not None:
            self.warn("unclosed_region", "The file ends inside a region.")
            self.end_region()
        while self.frames:
            self.warn("unclosed_block", "The file ends inside a block or step-and-repeat.")
            self.close_frame()
        self.finish_legacy()

    # Extended commands

    def extended(self, blocks: list[str]) -> None:
        if blocks and blocks[0].startswith("AM"):
            self.macros[blocks[0][2:].strip()] = [re.sub(r"\s", "", b) for b in blocks[1:]]
            return
        for block in blocks:
            code, rest = block[:2], block[2:]
            if code in ("TF", "TA", "TO", "TD"):
                self.attribute(code, rest)
            elif code in _EXTENDED:
                try:
                    _EXTENDED[code](self, re.sub(r"\s", "", rest))
                except (ValueError, ZeroDivisionError, RecursionError, IndexError) as exc:
                    raise self.fail(f"malformed {code} command: {exc}") from exc
            else:
                self.warn("unknown_command", f"Unknown extended command {code}.")

    def attribute(self, code: str, rest: str) -> None:
        """Objects share the dictionaries in force, so every change makes a new one."""
        name, *values = rest.strip().split(",")
        if code == "TD":

            def without(store: Attributes) -> Attributes:
                return {k: v for k, v in store.items() if name and k != name}

            self.aperture_attributes = without(self.aperture_attributes)
            self.object_attributes = without(self.object_attributes)
            return
        if name.startswith(".") and name not in _KNOWN_ATTRIBUTES[code]:
            self.warn("unknown_attribute", f"Unknown standard attribute {name}.")
        entry = {
            name: tuple(
                re.sub(r"\\u([0-9A-Fa-f]{4})", lambda m: chr(int(m[1], 16)), v) for v in values
            )
        }
        if code == "TF":
            self.file.attributes |= entry
        elif code == "TA":
            self.aperture_attributes = {**self.aperture_attributes, **entry}
        else:
            self.object_attributes = {**self.object_attributes, **entry}

    def set_format(self, rest: str) -> None:
        match = re.fullmatch(r"([LTD]?)([AI]?)(?:[NGDM]\d+)*X(\d)(\d)Y(\d)(\d)", rest)
        if not match:
            raise ValueError("bad number format")
        if match[1] != "L":
            self.deprecated(f"The number format FS{rest}")
        if match[2] == "I":
            self.incremental = True
            self.deprecated("Incremental notation")
        zeros = "trailing" if match[1] == "T" else "leading"
        x, y = (NumberFormat(int(match[i]), int(match[i + 1]), zeros) for i in (3, 5))
        self.formats = {"X": x, "I": x, "Y": y, "J": y}
        self.file.format = x

    def set_units(self, rest: str) -> None:
        if rest not in ("MM", "IN"):
            raise ValueError("units must be MM or IN")
        self.unit = INCH if rest == "IN" else 1.0
        self.file.units = "in" if rest == "IN" else "mm"

    def millimetres(self) -> float:
        """Size of the file's unit."""
        if self.unit is None:
            self.warn("units_missing", "No units are set; millimetres are assumed.")
            self.set_units("MM")
        return self.unit or 1.0

    def define_aperture(self, rest: str) -> None:
        match = re.fullmatch(r"D(\d+)([^,]+)(?:,(.*))?", rest)
        if not match or int(match[1]) < 10:
            raise ValueError("bad aperture definition")
        template, unit = match[2], self.millimetres()
        values = [float(v) for v in re.split("[xX]", match[3])] if match[3] else []
        if not all(abs(v) < MAX_SIZE for v in values):
            raise ValueError("an aperture size is out of range")
        if template in self.macros:
            shape = _macro_shape(
                self.macros[template],
                values,
                unit,
                lambda message: self.warn("deprecated_command", message),
            )
        else:
            # The vertex count and angle of a polygon are the only values that are not lengths.
            values = [
                v if template == "P" and i in (1, 2) else v * unit for i, v in enumerate(values)
            ]
            shape = self.standard_shape(template, values)
        self.add_aperture(
            Aperture(int(match[1]), template, tuple(values), shape, self.aperture_attributes)
        )

    def standard_shape(self, template: str, values: list[float]) -> Paths:
        sizes = {"C": 1, "R": 2, "O": 2, "P": 2}
        if template not in sizes:
            raise ValueError(f"unknown aperture template {template}")
        if len(values) < sizes[template]:
            raise ValueError(f"aperture {template} has too few parameters")
        centre, first, hole = (0.0, 0.0), values[0], values[sizes[template] :]
        if template == "C":
            shape = [to_nm(circle(centre, first))] if first > 0 else []
        elif template == "R":
            shape = [to_nm(rectangle(centre, first, values[1]))]
        elif template == "O":
            reach = abs(first - values[1]) / 2
            end = (reach, 0.0) if first > values[1] else (0.0, reach)
            shape = Segment((-end[0], -end[1]), end).stroke(min(first, values[1]))
        else:
            if not 3 <= values[1] <= 12:
                raise ValueError("a polygon aperture has 3 to 12 vertices")
            angle, hole = (hole[0] if hole else 0.0), hole[1:]
            shape = [to_nm(regular_polygon(centre, first, int(values[1]), angle))]
        if len(hole) > 1:
            self.deprecated("A rectangular aperture hole")
            shape = clip("difference", shape, [to_nm(rectangle(centre, *hole[:2]))])
        elif hole and hole[0] > 0:
            shape = clip("difference", shape, [to_nm(circle(centre, hole[0]))])
        return shape

    def add_aperture(self, aperture: Aperture) -> None:
        if aperture.code in self.file.apertures:
            self.warn("aperture_redefined", f"D{aperture.code} is defined more than once.")
        self.file.apertures[aperture.code] = aperture

    def block_aperture(self, rest: str) -> None:
        if rest:
            self.open_frame("AB", (int(rest.removeprefix("D")),))
        elif self.frames and self.frames[-1][0] == "AB":
            self.close_frame()
        else:
            raise ValueError("no block aperture is open")

    def step_repeat(self, rest: str) -> None:
        if self.frames and self.frames[-1][0] == "SR":
            self.close_frame()
        match = re.fullmatch(r"(?:X(\d+))?(?:Y(\d+))?(?:I([-+\d.]+))?(?:J([-+\d.]+))?", rest)
        if not match:
            raise ValueError("bad step-and-repeat")
        nx, ny = int(match[1] or 1), int(match[2] or 1)
        if nx * ny != 1:
            unit = self.millimetres()
            self.file.step_repeats += 1
            self.open_frame("SR", (nx, ny, *(float(match[i] or 0) * unit for i in (3, 4))))

    def open_frame(self, kind: str, values: tuple[float, ...]) -> None:
        self.frames.append((kind, values, self.sink, self.uses))
        self.sink, self.uses = [], Counter()

    def close_frame(self) -> None:
        kind, values, outer, outer_uses = self.frames.pop()
        inner, uses = self.sink, self.uses
        self.sink, self.uses = outer, outer_uses
        if kind == "AB":
            self.add_aperture(Aperture(int(values[0]), "block", block=tuple(inner)))
            return
        nx, ny, dx, dy = int(values[0]), int(values[1]), *values[2:]
        self.reserve(nx * ny * len(inner))
        for code, count in uses.items():
            self.uses[code] += count * nx * ny
        self.sink.extend(
            o.placed(IDENTITY, i * dx, j * dy) for i in range(nx) for j in range(ny) for o in inner
        )

    def set_polarity(self, rest: str) -> None:
        if rest not in ("D", "C"):
            raise ValueError("polarity must be D or C")
        self.dark = rest == "D"

    def set_transform(self, code: str, rest: str) -> None:
        if code == "LM":
            if rest not in ("N", "X", "Y", "XY"):
                raise ValueError("mirroring must be N, X, Y or XY")
            self.mirror = rest
        elif code == "LR":
            self.angle = float(rest)
        else:
            self.scale = float(rest)
            if not 0 < self.scale < 1000:
                raise ValueError("the scale is out of range")
        # Mirror first, then scale and rotate. %LMX negates the X coordinates.
        x, y = (-self.scale if axis in self.mirror else self.scale for axis in "XY")
        flip = (x, 0.0, 0.0, y)
        self.matrix = multiply(rotation(self.angle), flip) if self.angle else flip

    def set_legacy(self, code: str, rest: str) -> None:
        self.deprecated(code)
        if code == "IP":
            negative = rest == "NEG"
            self.file.layer = replace(self.file.layer, negative=negative)
            if negative:
                self.warn("negative_image", "The image is negative (IPNEG) but measured as drawn.")
        elif code == "AS":
            self.legacy[code] = (float(rest == "AYBX"), 0.0)
        elif code == "IR":
            self.legacy[code] = (float(rest), 0.0)
        elif code in ("MI", "SF", "OF"):
            found = dict(re.findall(r"([AB])([-+\d.]+)", rest))
            unit = self.millimetres() if code == "OF" else 1.0
            a, b = (float(found.get(k, code == "SF")) * unit for k in "AB")
            self.legacy[code] = (a, b)

    def finish_legacy(self) -> None:
        """Apply the deprecated whole-image commands: AS, MI, SF, OF, then IR."""
        none = (0.0, 0.0)
        factors = zip(self.legacy.get("MI", none), self.legacy.get("SF", (1.0, 1.0)), strict=True)
        a, b = (-factor if mirrored else factor for mirrored, factor in factors)
        swap = (0.0, 1.0, 1.0, 0.0) if self.legacy.get("AS", none)[0] else IDENTITY
        angle = self.legacy.get("IR", none)[0]
        turn = rotation(angle) if angle else IDENTITY
        matrix = multiply(turn, multiply((a, 0.0, 0.0, b), swap))
        offset = apply(turn, self.legacy.get("OF", none))
        if matrix != IDENTITY or offset != none:
            # Except for the rotation, these commands move coordinates and leave apertures alone.
            self.file.objects[:] = [
                o.placed(matrix, *offset, aperture_matrix=turn) for o in self.file.objects
            ]

    # Word commands

    def word(self, text: str) -> None:
        if re.match(r"G0?4(?!\d)", text):
            if match := re.match(r"G0?4\s*#@!\s*(T[FAOD])(.*)", text):
                self.attribute(match[1], match[2])
            return
        text = re.sub(r"\s", "", text)
        words = _WORD.findall(text)
        if "".join(letter + number for letter, number in words) != text:
            raise self.fail(f"cannot read the command {text[:40]!r}")
        coordinates: dict[str, float] = {}
        operation: int | None = None
        for letter, number in words:
            if letter in "XYIJ":
                coordinates[letter] = self.coordinate(letter, number)
                continue
            code = int(number) if number.isdigit() else -1
            if letter == "G":
                self.general(code)
            elif letter == "M":
                self.done = self.done or code in (0, 2, 30)
                if code != 2:
                    self.deprecated(f"M{number}")
            elif code >= 10:
                self.aperture = self.file.apertures.get(code)
                if self.aperture is None:
                    raise self.fail(f"aperture D{code} is not defined")
            elif code in (1, 2, 3):
                operation = code
            else:
                raise self.fail(f"unknown code D{number}")
        if operation is None and coordinates:
            operation = self.operation
            self.deprecated("A coordinate without D01, D02 or D03")
        if operation is not None:
            self.operation = operation
            self.operate(operation, coordinates)

    def coordinate(self, letter: str, number: str) -> float:
        if not self.formats:
            raise self.fail("a coordinate comes before the number format (FS)")
        try:
            value = self.formats[letter].read(number) * self.millimetres()
        except ValueError as exc:
            raise self.fail(f"bad coordinate {letter}{number[:40]}") from exc
        if abs(value) > MAX_SIZE:
            raise self.fail(f"coordinate {letter}{number[:40]} is out of range")
        return value

    def general(self, code: int) -> None:
        if code in (1, 2, 3):
            self.mode = code
        elif code == 36:
            self.region, self.region_line = [], self.line
        elif code == 37:
            self.end_region()
        elif code in (74, 75):
            self.single_quadrant = code == 74
            if code == 74:
                self.deprecated("Single-quadrant mode (G74)")
        elif code in (54, 55, 70, 71, 90, 91):
            self.deprecated(f"G{code}")
            if code in (70, 71):
                self.set_units("IN" if code == 70 else "MM")
            elif code in (90, 91):
                self.incremental = code == 91
        else:
            self.warn("unknown_command", f"Unknown command G{code:02d}.")

    def operate(self, operation: int, c: dict[str, float]) -> None:
        start = self.point
        base = start if self.incremental else (0.0, 0.0)
        x = base[0] + c["X"] if "X" in c else start[0]
        y = base[1] + c["Y"] if "Y" in c else start[1]
        end = self.point = (x, y)
        if operation == 2:
            if self.region is not None:
                self.region.append([])
            return
        segment = None
        if operation == 1:
            segment = self.segment(start, end, c.get("I", 0.0), c.get("J", 0.0))
            if self.region is not None:
                if not self.region:
                    self.region.append([])
                self.region[-1].append(segment)
                return
        elif self.region is not None:
            raise self.fail("a flash (D03) is not allowed inside a region")
        aperture = self.aperture
        if aperture is None:
            raise self.fail("no aperture is selected")
        self.uses[aperture.code] += 1
        if aperture.block is not None:
            if segment:
                raise self.fail("a block aperture cannot draw")
            self.reserve(len(aperture.block))
            self.sink.extend(
                o.placed(self.matrix, x, y, invert=not self.dark) for o in aperture.block
            )
            return
        if segment and aperture.template != "C":
            self.deprecated("Drawing with an aperture that is not a circle")
        self.reserve(1)
        self.sink.append(
            FabObject(
                "flash" if segment is None else "arc" if segment.centre else "draw",
                self.line,
                self.dark,
                start if segment else end,
                aperture,
                ((segment,),) if segment else (),
                self.matrix,
                self.object_attributes,
                aperture.attributes,
            )
        )

    def reserve(self, count: int) -> None:
        self.total += count
        if self.total > MAX_OBJECTS:
            raise self.fail(f"the file holds more than {MAX_OBJECTS} objects")

    def segment(self, start: Point, end: Point, i: float, j: float) -> Segment:
        if self.mode == 1:
            return Segment(start, end)
        clockwise = self.mode == 2
        if not self.single_quadrant:
            if i == j == 0:
                self.warn("bad_arc", "An arc without a centre is read as a line.")
                return Segment(start, end)
            return Segment(start, end, (start[0] + i, start[1] + j), clockwise)
        if start == end:
            return Segment(start, end)
        # I and J have no sign here: take the centre that fits best within 90 degrees.
        candidates = [
            Segment(start, end, (start[0] + a * abs(i), start[1] + b * abs(j)), clockwise)
            for a in (1, -1)
            for b in (1, -1)
        ]

        def misfit(s: Segment) -> tuple[bool, float]:
            assert s.centre is not None
            difference = abs(math.dist(s.start, s.centre) - math.dist(s.end, s.centre))
            return abs(s.sweep) > math.pi / 2 + 1e-3, difference

        return min(candidates, key=misfit)

    def end_region(self) -> None:
        if self.region is None:
            self.warn("stray_region_end", "G37 without G36 is ignored.")
            return
        contours = [c for c in self.region if c]
        for contour in contours:
            if math.dist(contour[-1].end, contour[0].start) > 1e-9:
                message = "A region contour is not closed."
                self.file.warn("unclosed_region", message, self.region_line)
                contour.append(Segment(contour[-1].end, contour[0].start))
        self.region = None
        if contours:
            self.reserve(1)
            self.sink.append(
                FabObject(
                    "region",
                    self.region_line,
                    self.dark,
                    contours[0][0].start,
                    contours=tuple(tuple(c) for c in contours),
                    attributes=self.object_attributes,
                    aperture_attributes=self.aperture_attributes,
                )
            )


def _with_code(
    method: Callable[[_GerberParser, str, str], None], code: str
) -> Callable[[_GerberParser, str], None]:
    return lambda parser, rest: method(parser, code, rest)


_EXTENDED: dict[str, Callable[[_GerberParser, str], None]] = {
    "FS": _GerberParser.set_format,
    "MO": _GerberParser.set_units,
    "AD": _GerberParser.define_aperture,
    "AB": _GerberParser.block_aperture,
    "SR": _GerberParser.step_repeat,
    "LP": _GerberParser.set_polarity,
    **{c: _with_code(_GerberParser.set_transform, c) for c in ("LM", "LR", "LS")},
    **{
        c: _with_code(_GerberParser.set_legacy, c)
        for c in ("IP", "IR", "MI", "SF", "OF", "AS", "IN", "LN")
    },
}


# --- Excellon --------------------------------------------------------------------------------


class _DrillParser:
    def __init__(self, file: FabFile) -> None:
        self.file = file
        self.line = 0
        self.inch = False
        self.zeros: Literal["leading", "trailing"] = "leading"
        self.digits: tuple[int, int] | None = None
        self.decimal = True
        self.point: Point = (0.0, 0.0)
        self.incremental = False
        self.tool: Aperture | None = None
        self.plated: bool | None = None
        self.hole_attributes: Attributes = {}
        self.routing = False
        self.motion = 0
        self.stroke: list[Segment] | None = None

    def fail(self, message: str) -> _ParseError:
        return _ParseError(self.line, message)

    def run(self) -> None:
        file, header = self.file, True
        for self.line, raw in enumerate(file.text.split("\n"), 1):
            line = re.sub(r"\s", "", raw)
            if line.startswith(";"):
                self.comment(line[1:])
            elif re.match(r"T\d+.*C[\d.]", line):
                self.define_tool(line)
            elif line in ("%", "M95"):
                header = False
            elif match := re.match(r"(METRIC|INCH|M71|M72)(.*)", line):
                self.inch = match[1] in ("INCH", "M72")
                # LZ and TZ name the zeros that are kept.
                self.zeros = "trailing" if "LZ" in match[2] else "leading"
                if digits := re.search(r"(0+)\.(0+)", match[2]):
                    self.digits = len(digits[1]), len(digits[2])
            elif re.match(r"ICI(,ON)?$", line):
                self.incremental = True
            elif line in ("M30", "M00"):
                break
            elif not header or re.match(r"[GTXY]\d", line):
                self.body(line)
        else:
            file.warn("missing_end", "The file does not end with M30.", self.line)
        self.lift()
        file.units = "in" if self.inch else "mm"
        if self.decimal:
            file.format = NumberFormat(*(self.digits or (None, None)))
        else:
            file.format = self.format

    @property
    def unit(self) -> float:
        return INCH if self.inch else 1.0

    @property
    def format(self) -> NumberFormat:
        return NumberFormat(*(self.digits or ((2, 4) if self.inch else (3, 3))), self.zeros)

    def comment(self, text: str) -> None:
        plating = {"plated": True, "nonplated": False}
        if match := re.match(r"#@!(TF|TA)(\.\w+),(.*)", text):
            values = tuple(match[3].split(","))
            if match[1] == "TA":
                self.hole_attributes = {match[2]: values}
                return
            self.file.attributes[match[2]] = values
            if match[2] == ".FileFunction":
                self.plated = plating.get(values[0].lower())
        elif match := re.match(r"TYPE=(NON_?)?PLATED", text, re.IGNORECASE):
            self.plated = match[1] is None
        elif match := re.match(r"(?:FILE_)?FORMAT=\{?(\d):(\d)", text):
            self.digits = int(match[1]), int(match[2])

    def define_tool(self, line: str) -> None:
        match = re.match(r"T(\d+).*?C(\d*\.?\d+)", line)
        size = float(match[2]) * self.unit if match else 0.0
        if match is None or not 0 < size < MAX_SIZE:
            raise self.fail("bad tool definition")
        code = int(match[1])
        attributes, self.hole_attributes = self.hole_attributes, {}
        function = attributes.get(".AperFunction", ("",))[0].lower()
        plated = {"plated": True, "nonplated": False}.get(function, self.plated)
        self.file.plated[code] = plated
        shape = [to_nm(circle((0, 0), size))]
        self.file.apertures[code] = Aperture(code, "C", (size,), shape, attributes)

    def coordinates(self, text: str) -> dict[str, float]:
        result: dict[str, float] = {}
        for letter, number in re.findall(r"([XYIJA])([+-]?[\d.]+)", text):
            self.decimal = self.decimal and "." in number
            try:
                value = self.format.read(number) * self.unit
            except ValueError as exc:
                raise self.fail(f"bad coordinate {letter}{number[:40]}") from exc
            if abs(value) > MAX_SIZE:
                raise self.fail(f"coordinate {letter}{number[:40]} is out of range")
            result[letter] = value
        return result

    def body(self, line: str) -> None:
        if match := re.fullmatch(r"T(\d+)(?:[FSHBZ].*)?", line):
            self.lift()
            code = int(match[1])
            if code and code not in self.file.apertures:
                raise self.fail(f"tool T{code} is not defined")
            self.tool = self.file.apertures.get(code)
            return
        for part in re.findall(r"[GMR]\d+|(?:[XYIJA][+-]?[\d.]+)+|.", line):
            if part in ("G90", "G91"):
                self.incremental = part == "G91"
            elif part == "G05":
                self.lift()
                self.routing = False
            elif part in ("G00", "G01", "G02", "G03"):
                self.routing, self.motion = True, int(part[1:])
            elif part == "G85":
                self.motion = 85
            elif part == "M15":
                self.stroke = []
            elif part in ("M16", "M17"):
                self.lift()
            elif len(part) > 1 and part[0] == "R":
                self.motion = -int(part[1:])
            elif len(part) > 1 and part[0] in "XYIJA":
                self.move(part)
            elif len(part) < 2:
                raise self.fail(f"cannot read the line {line[:40]!r}")

    def move(self, text: str) -> None:
        start, words = self.point, self.coordinates(text)
        if self.motion < 0:  # R<n>X..Y.. repeats the last hole n times, one step apart
            count, self.motion = min(-self.motion, MAX_OBJECTS), 0
            for _ in range(count):
                x, y = self.point
                self.point = x + words.get("X", 0.0), y + words.get("Y", 0.0)
                self.hit()
            return
        base = start if self.incremental else (0.0, 0.0)
        x = base[0] + words["X"] if "X" in words else start[0]
        y = base[1] + words["Y"] if "Y" in words else start[1]
        end = self.point = (x, y)
        if self.motion == 85:
            self.motion = 0
            if not self.file.objects or self.tool is None:
                raise self.fail("a slot (G85) has no start")
            self.file.objects.pop()  # the start of the slot was read as a hole
            self.file.uses[self.tool.code] -= 1
            self.hit((Segment(start, end),))
        elif not self.routing:
            self.hit()
        elif self.stroke is not None and self.motion:
            self.stroke.append(self.route(start, end, words))

    def route(self, start: Point, end: Point, words: dict[str, float]) -> Segment:
        if self.motion == 1:
            return Segment(start, end)
        clockwise = self.motion == 2
        if "I" in words or "J" in words:
            centre = start[0] + words.get("I", 0.0), start[1] + words.get("J", 0.0)
            return Segment(start, end, centre, clockwise)
        chord, radius = math.dist(start, end), abs(words.get("A", 0.0))
        if not chord or radius < chord / 2 - 1e-3:
            raise self.fail("a routed arc has no usable radius")
        height = math.sqrt(max(0.0, radius**2 - chord**2 / 4)) * (-1 if clockwise else 1)
        middle = Segment(start, end).midpoint
        centre = (
            middle[0] - (end[1] - start[1]) / chord * height,
            middle[1] + (end[0] - start[0]) / chord * height,
        )
        return Segment(start, end, centre, clockwise)

    def lift(self) -> None:
        if self.stroke:
            self.hit(tuple(self.stroke))
        self.stroke = None

    def hit(self, segments: tuple[Segment, ...] = ()) -> None:
        if self.tool is None:
            raise self.fail("no tool is selected")
        if len(self.file.objects) >= MAX_OBJECTS:
            raise self.fail(f"the file holds more than {MAX_OBJECTS} holes")
        self.file.uses[self.tool.code] += 1
        self.file.objects.append(
            FabObject(
                "drill_hit",
                self.line,
                True,
                segments[0].start if segments else self.point,
                self.tool,
                (segments,) if segments else (),
                aperture_attributes=self.tool.attributes,
            )
        )


# --- Sets ------------------------------------------------------------------------------------


def detect_type(data: bytes) -> FileType:
    """The type of a file from its content (A-GBR-01 step 2)."""
    head = data[: 64 * 1024].decode("utf-8-sig", "replace").lstrip()
    if head.startswith("{"):
        try:
            job: Any = json.loads(data.decode("utf-8-sig"))
        except (ValueError, RecursionError):
            return "unknown"
        header: Any = job.get("Header")
        known = isinstance(header, dict) and "GenerationSoftware" in header
        return "gerber_job" if known or "FilesAttributes" in job else "unknown"
    if "%FS" in head and any(mark in head for mark in ("%MO", "G04", "%TF", "%AD")):
        return "gerber_x2" if "%TF" in head else "gerber_x1"
    tools = re.search(r"^T\d+.*C[\d.]+", head, re.MULTILINE)
    if head.startswith("M48") or (tools and re.search(r"^(METRIC|INCH)", head, re.MULTILINE)):
        return "excellon"
    return "unknown"


def parse_file(path: str, data: bytes) -> FabFile:
    """Parse one file. Damage ends up in ``error``; everything before it is kept."""
    file = FabFile(path, data, detect_type(data))
    if file.is_gerber or file.is_drill:
        try:
            (_GerberParser(file) if file.is_gerber else _DrillParser(file)).run()
        except _ParseError as exc:
            file.error = exc.issue
    return file


def _unsafe(message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, reason="archive_unsafe", field="archive")


def read_archive(path: Path) -> list[tuple[str, bytes]]:
    """The files of a zip. All entries are checked before any is read; nothing is unpacked."""
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ARCHIVE_ENTRIES:
                raise _unsafe(f"The archive has more than {MAX_ARCHIVE_ENTRIES} entries.")
            for entry in entries:
                name = entry.filename.replace("\\", "/")
                if name.startswith("/") or ":" in name or ".." in name.split("/"):
                    raise _unsafe(f"The entry {name!r} points outside the archive.")
                if stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise _unsafe(f"The entry {name!r} is not a plain file.")
                if entry.file_size > MAX_FILE_BYTES:
                    raise _unsafe(f"The entry {name!r} is too large.")
            if sum(e.file_size for e in entries) > MAX_ARCHIVE_BYTES:
                raise _unsafe("The archive is too large when unpacked.")
            return [(e.filename, archive.read(e)) for e in entries if not e.is_dir()]
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, zlib.error) as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The archive cannot be read: {exc}",
            reason="archive_unreadable",
            field="archive",
        ) from exc


def job_data(file: FabFile) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(file.text))


def job_files(job: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The job file's ``FilesAttributes`` by path."""
    listed: Any = job.get("FilesAttributes")
    entries = cast(list[Any], listed) if isinstance(listed, list) else []
    dicts = [cast(dict[str, Any], e) for e in entries if isinstance(e, dict)]
    return {e["Path"]: e for e in dicts if isinstance(e.get("Path"), str)}


#: Layer group -> (X2 function, KiCad layer suffix, names used in KiCad file names)
_SIDED: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "copper": ("Copper", "Cu", ("Cu",)),
    "soldermask": ("Soldermask", "Mask", ("Mask",)),
    "legend": ("Legend", "SilkS", ("Silkscreen", "SilkS")),
    "paste": ("Paste", "Paste", ("Paste",)),
    "glue": ("Glue", "Adhes", ("Adhesive", "Adhes")),
    "assemblydrawing": ("AssemblyDrawing", "Fab", ("Fab",)),
}
_EXTENSIONS = {
    "gtl": "Copper,L1,Top", "gbl": "Copper,,Bot", "gts": "Soldermask,Top",
    "gbs": "Soldermask,Bot", "gto": "Legend,Top", "gbo": "Legend,Bot", "gtp": "Paste,Top",
    "gbp": "Paste,Bot", "gta": "Glue,Top", "gba": "Glue,Bot", "gko": "Profile,NP",
    "gm1": "Profile,NP",
}  # fmt: skip


def _from_name(name: str) -> tuple[str | None, str | None]:
    """(X2 function, KiCad layer) from KiCad and Protel file-name conventions."""
    stem, _, extension = name.rpartition(".")
    extension = extension.lower()
    if match := re.search(r"(?:^|[-_.])([FB])[_.]([A-Za-z]+)$", stem):
        side, word = match.groups()
        if word in ("Courtyard", "CrtYd"):
            return None, f"{side}.CrtYd"
        for function, suffix, names in _SIDED.values():
            if word in names:
                number = {"F": "L1,", "B": ","}[side] if function == "Copper" else ""
                return f"{function},{number}{'Top' if side == 'F' else 'Bot'}", f"{side}.{suffix}"
    if match := re.search(r"(?:^|[-_.])In(\d+)[_.]Cu$", stem):
        return f"Copper,L{int(match[1]) + 1},Inr", f"In{match[1]}.Cu"
    if re.search(r"Edge[_.]Cuts$", stem):
        return "Profile,NP", "Edge.Cuts"
    if match := re.search(r"(?:^|[-_. ])(N?)PTH$", stem, re.IGNORECASE):
        return ("NonPlated" if match[1] else "Plated"), None
    if match := re.fullmatch(r"gp?(\d+)", extension):
        return f"Copper,L{int(match[1]) + 1},Inr", None
    return _EXTENSIONS.get(extension), None


def _is_outline(file: FabFile) -> bool:
    """One closed loop of thin strokes and nothing else."""
    neighbours: defaultdict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    for o in file.objects:
        aperture = o.aperture
        thin = aperture is not None and aperture.template == "C" and aperture.params[0] <= 0.3
        if o.kind not in ("draw", "arc") or not thin:
            return False
        a, b = to_nm((o.contours[0][0].start, o.contours[0][0].end))
        neighbours[a].append(b)
        neighbours[b].append(a)
    if not neighbours or any(len(ends) != 2 for ends in neighbours.values()):
        return False
    first = next(iter(neighbours))
    seen, queue = {first}, [first]
    while queue:
        fresh = set(neighbours[queue.pop()]) - seen
        seen |= fresh
        queue += fresh
    return len(seen) == len(neighbours)


def _identify(file: FabFile, entry: Mapping[str, Any]) -> Layer:
    """A-GBR-01 step 4: X2 attribute, job file, file name, then content."""
    function, kicad = _from_name(file.name)
    source: LayerSource | None = "filename" if function or kicad else None
    if ".FileFunction" in file.attributes:
        function, source = ",".join(file.attributes[".FileFunction"]), "x2"
    elif entry.get("FileFunction"):
        function, source = str(entry["FileFunction"]), "job_file"
    elif source is None and file.is_gerber and _is_outline(file):
        function, source = "Profile", "content"
    stated = file.attributes.get(".FilePolarity") or (str(entry.get("FilePolarity", "")),)
    negative = file.layer.negative or stated[0].lower() == "negative"
    layer = Layer(function, source, negative)
    if layer.group == "profile":
        kicad = "Edge.Cuts"
    elif layer.group == "copper" and layer.side == "inner":
        kicad = f"In{layer.copper_number - 1}.Cu" if layer.copper_number else None
    elif layer.group in _SIDED and layer.side in ("top", "bottom"):
        kicad = ("F" if layer.side == "top" else "B") + f".{_SIDED[layer.group][1]}"
    return replace(layer, kicad_layer=kicad)


@dataclass
class FabSet:
    files: list[FabFile]
    job: dict[str, Any] | None = None

    @property
    def drawn(self) -> list[FabFile]:
        return [f for f in self.files if f.is_gerber or f.is_drill]

    @property
    def box(self) -> Box | None:
        return join_boxes(f.box for f in self.files)

    def find(self, name: str) -> FabFile | None:
        """A file by path, or by file name when only one file has that name."""
        exact = [f for f in self.files if f.path == name]
        named = [f for f in self.files if f.name == name]
        return exact[0] if exact else named[0] if len(named) == 1 else None

    def key(self, file: FabFile) -> str:
        """The shortest name that ``find`` takes for this file."""
        return file.name if self.find(file.name) is file else file.path


def load_set(sources: Iterable[tuple[str, bytes]]) -> FabSet:
    files = [parse_file(path, data) for path, data in sources]
    if all(f.type == "unknown" for f in files):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "None of the files is a Gerber, Excellon or Gerber job file.",
            reason="no_recognised_files",
        )
    job = next((job_data(f) for f in files if f.type == "gerber_job"), None)
    found = FabSet(files, job)
    listed = {PurePosixPath(p.replace("\\", "/")).name: e for p, e in job_files(job or {}).items()}
    for file in found.drawn:
        file.layer = _identify(file, listed.get(file.name, {}))
    copper = sum(f.layer.group == "copper" for f in files)
    for file in files:  # the number of a bottom layer known by name follows from the count
        if file.layer.function == "Copper,,Bot":
            file.layer = replace(file.layer, function=f"Copper,L{max(2, copper)},Bot")
    return found
