# SPDX-License-Identifier: Apache-2.0
"""KiCad 10 text expressions, ``@{...}`` (A-INV-PRJ-02).

The functions come from the text expression section of the KiCad 10 Schematic Editor manual. What
the manual leaves open, such as number formatting, rounding and which values can be compared, was
read from text that kicad-cli plots; tests/tools/project/test_expand_kicad.py repeats that
comparison against the installed KiCad.

Numbers with an SI prefix inside follow the KiCad release (see ``release``): from 10.0.9 the digits
after the prefix are the fraction (``4k7`` is 4700, ``2R2`` is 2.2, ``47n5`` is 47.5n), as the
manual describes. 10.0.6 read them as more digits of the number (``4k7`` was 47000) and did not
know ``R``. A NaN is shown as the C library of this machine prints KiCad's: ``-nan`` on Linux
on x86, ``nan`` elsewhere.
"""

from __future__ import annotations

import math
import platform
import random
import re
import sys
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

from .e_series import E_SERIES
from .git import Git

Value = float | str
Release = tuple[int, ...]

#: The first release that reads ``4k7`` as 4.7k and knows ``R`` as the decimal mark.
SI_FRACTION_SINCE: Release = (10, 0, 9)
_X86 = {"x86_64", "amd64", "i386", "i686"}
_NAN = "-nan" if sys.platform.startswith("linux") and platform.machine().lower() in _X86 else "nan"

_UNITS = {"mm": 1.0, "cm": 10.0, "um": 0.001, "in": 25.4, '"': 25.4, "mil": 0.0254}
_UNITS |= {"thou": 0.0254, "deg": 1.0, "°": 1.0}
_PREFIXES = {"a": -18, "f": -15, "p": -12, "n": -9, "u": -6, "µ": -6, "μ": -6, "m": -3}
_PREFIXES |= {"k": 3, "K": 3, "M": 6, "G": 9, "T": 12, "P": 15, "E": 18, "R": 0}
_TOKEN = re.compile(
    r"""\s*(?:
      (?P<number>\d+\.?\d*(?:e[+-]?\d+)?|\.\d+(?:e[+-]?\d+)?)
        (?:\s*(?P<unit>mm|cm|um|in|mil|thou|deg|"|°)(?![A-Za-z0-9_])
          |(?P<prefix>[afpnuµμmkKMGTPER])(?P<rest>\d*))?(?![A-Za-z0-9_.])
      |(?P<string>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
      |(?P<name>[A-Za-z_]\w*)
      |(?P<op><=|>=|==|!=|[-+*/%^()<>,])
    )""",
    re.VERBOSE | re.DOTALL,
)
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}
MAX_DEPTH = 50


class ExpressionError(Exception):
    """Why KiCad would show the expression instead of a result."""


def evaluate(expression: str, *, git: Git | None = None, release: Release | None = None) -> str:
    """The text that KiCad shows for the inside of ``@{...}``.

    ``release`` is the KiCad that the text is for; None (no KiCad known) means the newest rules.
    """
    if not expression:
        return ""
    try:
        return show(_Parser(expression, git, release).parse())
    except (OverflowError, RecursionError) as exc:
        raise ExpressionError("the result is out of range") from exc


def show(value: Value) -> str:
    if isinstance(value, str):
        return value
    if math.isnan(value):
        return _NAN
    if not math.isfinite(value):
        return str(value)
    whole = round(value)
    if abs(value - whole) < 1e-10 and abs(value) < 1e16:
        return str(whole)
    return repr(value)


def _tokens(text: str, release: Release | None = None) -> list[tuple[str, Value]]:
    found: list[tuple[str, Value]] = []
    position, end = 0, len(text.rstrip())
    while position < end:
        match = _TOKEN.match(text, position)
        if match is None:
            raise ExpressionError(f"unexpected text at {text[position:].strip()[:20]!r}")
        position = match.end()
        if (number := match["number"]) is not None:
            found.append(("value", _number(number, match, release)))
        elif (string := match["string"]) is not None:
            plain = re.sub(
                r"\\(.)", lambda m: _ESCAPES.get(m[1], m[1]), string[1:-1], flags=re.DOTALL
            )
            found.append(("value", plain))
        else:
            kind = "name" if match["name"] else "op"
            found.append((kind, match[kind]))
    return found


def _number(digits: str, match: re.Match[str], release: Release | None = None) -> float:
    if (prefix := match["prefix"]) is not None:
        rest = match["rest"]
        fraction = release is None or release >= SI_FRACTION_SINCE
        if (rest and not digits.isdigit()) or (prefix == "R" and not (fraction and rest)):
            raise ExpressionError(f"{match[0].strip()!r} is not a number")
        if "e" in digits:
            value = float(digits) * 10.0 ** _PREFIXES[prefix]
        elif fraction:  # 4k7 is 4.7k
            value = float(f"{digits}{'.' + rest if rest else ''}e{_PREFIXES[prefix]}")
        else:  # KiCad before 10.0.9 read 4k7 as 47k
            value = float(f"{digits}{rest}e{_PREFIXES[prefix]}")
    else:
        value = float(digits) * _UNITS.get(match["unit"] or "", 1.0)
    if not math.isfinite(value):
        raise ExpressionError("the number is out of range")
    return value


def _float(value: Value) -> float:
    if isinstance(value, str):
        if not re.fullmatch(r"\s*[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?\s*", value):
            raise ExpressionError(f"{value!r} is not a number")
        return float(value)
    return value


class _Parser:
    """Recursive descent over ``comparison > sum > product > power > unary > atom``."""

    def __init__(self, text: str, git: Git | None, release: Release | None = None) -> None:
        self.tokens = _tokens(text, release)
        self.position = 0
        self.depth = 0
        self.git = git

    def parse(self) -> Value:
        value = self.comparison()
        if self.position < len(self.tokens):
            raise ExpressionError(f"unexpected {self.tokens[self.position][1]!r}")
        return value

    def take(self, *operators: str) -> str | None:
        if self.position < len(self.tokens):
            kind, text = self.tokens[self.position]
            if kind == "op" and text in operators:
                self.position += 1
                return str(text)
        return None

    def expect(self, operator: str) -> None:
        if self.take(operator) is None:
            raise ExpressionError(f"{operator!r} is missing")

    def comparison(self) -> Value:
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise ExpressionError("the expression is nested too deeply")
        left = self.sum()
        while operator := self.take("<=", ">=", "==", "!=", "<", ">"):
            left = _compare(left, operator, self.sum())
        self.depth -= 1
        return left

    def sum(self) -> Value:
        left = self.product()
        while operator := self.take("+", "-"):
            right = self.product()
            if operator == "-":
                left = _float(left) - _float(right)
            elif isinstance(left, str) or isinstance(right, str):
                left = show(left) + show(right)
            else:
                left += right
        return left

    def product(self) -> Value:
        left = self.power()
        while operator := self.take("*", "/", "%"):
            a, b = _float(left), _float(self.power())
            if operator == "*":
                left = a * b
            elif b == 0:
                raise ExpressionError("division by zero")
            else:
                left = a / b if operator == "/" else math.fmod(a, b)
        return left

    def power(self) -> Value:
        if operator := self.take("-", "+"):
            self.depth += 1
            if self.depth > MAX_DEPTH:
                raise ExpressionError("the expression is nested too deeply")
            value = _float(self.power())  # -2^2 is -(2^2)
            self.depth -= 1
            return -value if operator == "-" else value
        base = self.atom()
        if self.take("^"):
            return _power(_float(base), _float(self.power()))
        return base

    def atom(self) -> Value:
        if self.take("("):
            value = self.comparison()
            self.expect(")")
            return value
        if self.position >= len(self.tokens):
            raise ExpressionError("the expression is incomplete")
        kind, value = self.tokens[self.position]
        self.position += 1
        if kind == "value":
            return value
        if kind == "op":
            raise ExpressionError(f"unexpected {value!r}")
        self.expect("(")
        arguments: list[Value] = []
        if self.take(")") is None:
            arguments.append(self.comparison())
            while self.take(","):
                arguments.append(self.comparison())
            self.expect(")")
        return _call(str(value), arguments, self.git)


def _compare(a: Value, operator: str, b: Value) -> float:
    if isinstance(a, str) and isinstance(b, str) and operator in {"==", "!="}:
        return float((a == b) == (operator == "=="))
    x, y = _float(a), _float(b)
    results = {"<": x < y, ">": x > y, "<=": x <= y, ">=": x >= y, "==": x == y, "!=": x != y}
    return float(results[operator])


def _power(base: float, exponent: float) -> float:
    try:
        return math.pow(base, exponent)
    except OverflowError:
        return math.inf
    except ValueError:
        return math.inf if base == 0 else math.nan


# Functions --------------------------------------------------------------------------------------


def _round(x: float, places: float = 0) -> float:
    factor = 10.0 ** int(places)
    scaled = x * factor
    return math.copysign(math.floor(abs(scaled) + 0.5), scaled) / factor


def _root(x: float) -> float:
    if x < 0:
        raise ExpressionError("the square root of a negative number")
    return math.sqrt(x)


def _decibels(ratio: float, factor: float) -> float:
    if ratio <= 0:
        raise ExpressionError("the logarithm of a number that is not positive")
    return factor * math.log10(ratio)


def _shunt(a: float, b: float) -> float:
    return a * b / (a + b) if a + b else 0.0


def _fixed(x: float, places: float = 2) -> str:
    if not 0 <= places <= 20:
        raise ExpressionError("the precision is out of range")
    return f"{x:.{int(places)}f}"


def _series(value: float, name: str) -> tuple[float | None, float, float | None]:
    """The standard values below, nearest to and above ``value``."""
    bases = E_SERIES.get(name.upper())
    if bases is None or len(bases) == 1:  # KiCad's series start at E3
        raise ExpressionError(f"{name!r} is not an E series")
    if not value > 0 or not math.isfinite(value):
        raise ExpressionError("E series values are positive")
    decade = math.floor(math.log10(value))
    values = [float(f"{b}e{d - 2}") for d in (decade - 1, decade, decade + 1) for b in bases]
    below = max((v for v in values if v < value), default=None)
    above = min((v for v in values if v > value), default=None)
    return below, min(values, key=lambda v: abs(v - value)), above


def _nearest(value: float, series: str = "E24") -> float:
    return _series(value, series)[1]


def _up(value: float, series: str = "E24") -> float:
    return _series(value, series)[2] or value


def _down(value: float, series: str = "E24") -> float:
    return _series(value, series)[0] or value


def _split(text: str, mark: str, *, last: bool, after: bool) -> str:
    index = (text.rfind(mark[0]) if last else text.find(mark[0])) if mark else -1
    if index < 0:
        return text if last == after else ""
    return text[index + 1 :] if after else text[:index]


_EPOCH = date(1970, 1, 1)
_MONTHS = "January February March April May June July August September October November December"
_WEEKDAYS = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday"


def _day(days: float) -> date:
    try:
        return _EPOCH + timedelta(days=math.floor(days))
    except (OverflowError, ValueError) as exc:
        raise ExpressionError("the date is out of range") from exc


def _date(days: float, style: str = "ISO") -> str:
    return _styled(_day(days), style)


def _styled(day: date, style: str) -> str:
    month = _MONTHS.split()[day.month - 1]
    styles = {
        "us": f"{day:%m/%d/%Y}",
        "eu": f"{day:%d/%m/%Y}",
        "chinese": f"{day.year}年{day:%m}月{day:%d}日",
        "japanese": f"{day.year}年{day:%m}月{day:%d}日",
        "long": f"{month} {day.day}, {day.year}",
        "short": f"{month[:3]} {day.day}, {day.year}",
    }
    return styles.get(style.lower(), day.isoformat())


def _weekday(days: float) -> str:
    return _WEEKDAYS.split()[_day(days).weekday()]


def _clock(seconds: float, style: str = "ISO") -> str:
    try:
        moment = datetime.fromtimestamp(math.floor(seconds), UTC).astimezone()
    except (OverflowError, ValueError, OSError) as exc:
        raise ExpressionError("the time is out of range") from exc
    styles = {
        "12h": f"{moment.hour % 12 or 12}:{moment:%M:%S} {'AM' if moment.hour < 12 else 'PM'}",
        "hh_mm_ss": f"{moment:%Hh%Mm%Ss}",
        "filename": f"{moment:%Hh%Mm%Ss}",
        "short": f"{moment:%H:%M}",
    }
    return styles.get(style.lower(), f"{moment:%H:%M:%S}")


def _ascii(text: str, change: Callable[[str], str]) -> str:
    return "".join(change(c) if c.isascii() else c for c in text)


def _today() -> float:
    return float((datetime.now(UTC).date() - _EPOCH).days)


#: name -> (implementation, how to read each argument, number of required arguments).
#: ``n`` is a number and ``s`` a text; a trailing ``*`` repeats the last one.
_FUNCTIONS: dict[str, tuple[Callable[..., Value], str, int]] = {
    "abs": (math.fabs, "n", 1),
    "sqrt": (_root, "n", 1),
    "pow": (_power, "nn", 2),
    "floor": (lambda x: float(math.floor(x)), "n", 1),
    "ceil": (lambda x: float(math.ceil(x)), "n", 1),
    "round": (_round, "nn", 1),
    "min": (lambda *x: min(x), "n*", 1),
    "max": (lambda *x: max(x), "n*", 1),
    "sum": (lambda *x: float(sum(x)), "n*", 1),
    "avg": (lambda *x: sum(x) / len(x), "n*", 1),
    "random": (random.random, "", 0),
    "shunt": (_shunt, "nn", 2),
    "db": (lambda x: _decibels(x, 10), "n", 1),
    "dbv": (lambda x: _decibels(x, 20), "n", 1),
    "fromdb": (lambda x: _power(10, x / 10), "n", 1),
    "fromdbv": (lambda x: _power(10, x / 20), "n", 1),
    "enearest": (_nearest, "ns", 1),
    "eup": (_up, "ns", 1),
    "edown": (_down, "ns", 1),
    "upper": (lambda x: _ascii(x, str.upper), "s", 1),
    "lower": (lambda x: _ascii(x, str.lower), "s", 1),
    "concat": (lambda *x: "".join(x), "s*", 2),
    "beforefirst": (lambda x, c: _split(x, c, last=False, after=False), "ss", 2),
    "beforelast": (lambda x, c: _split(x, c, last=True, after=False), "ss", 2),
    "afterfirst": (lambda x, c: _split(x, c, last=False, after=True), "ss", 2),
    "afterlast": (lambda x, c: _split(x, c, last=True, after=True), "ss", 2),
    "format": (_fixed, "nn", 1),
    "fixed": (_fixed, "nn", 1),
    "currency": (lambda x, symbol="$": f"{symbol}{x:.2f}", "ns", 1),
    "today": (_today, "", 0),
    "now": (lambda: float(math.floor(time.time())), "", 0),
    "dateformat": (_date, "ns", 1),
    "weekdayname": (_weekday, "n", 1),
    "timeformat": (_clock, "ns", 1),
}
_UNKNOWN = "<unknown>"


def _call(name: str, arguments: list[Value], git: Git | None) -> Value:
    if name == "if":
        if len(arguments) != 3:
            raise ExpressionError("if() needs three arguments")
        return arguments[1] if _float(arguments[0]) else arguments[2]
    if name.startswith("vcs"):
        return _vcs(name, arguments, git)
    if name not in _FUNCTIONS:
        raise ExpressionError(f"there is no function {name!r}")
    function, kinds, required = _FUNCTIONS[name]
    repeats = kinds.endswith("*")
    if len(arguments) < required or (not repeats and len(arguments) > len(kinds)):
        raise ExpressionError(f"{name}() has the wrong number of arguments")
    kinds = kinds[0] * len(arguments) if repeats else kinds
    return function(
        *(_float(a) if kind == "n" else show(a) for a, kind in zip(arguments, kinds, strict=False))
    )


_VCS_FIELDS = {
    "identifier": "%H",
    "author": "%an",
    "authoremail": "%ae",
    "committer": "%cn",
    "committeremail": "%ce",
    "commitdate": "%ct",
}


def _vcs(name: str, arguments: list[Value], git: Git | None) -> Value:
    """Facts about the commit that is checked out, or about the last one that changed a file."""

    def number(index: int, default: float) -> float:
        return _float(arguments[index]) if index < len(arguments) else default

    def text(index: int, default: str) -> str:
        return show(arguments[index]) if index < len(arguments) else default

    what = name.removeprefix("vcs")
    if what == "branch":
        return (git and git.run("rev-parse", "--abbrev-ref", "HEAD")) or _UNKNOWN
    if what in {"dirty", "dirtysuffix"}:
        untracked = number(0 if what == "dirty" else 1, 0)
        status = git and git.run("status", "--porcelain", f"-u{'normal' if untracked else 'no'}")
        return float(bool(status)) if what == "dirty" else text(0, "-dirty") if status else ""
    if what in {"nearestlabel", "labeldistance"}:
        tags = ("--tags",) if number(1, 0) else ()
        found = git and git.run("describe", "--long", *tags, f"--match={text(0, '*')}")
        label, distance, _ = found.rsplit("-", 2) if found else (_UNKNOWN, "0", "")
        return label if what == "nearestlabel" else float(distance)
    path: tuple[str, ...] = ()
    if what.startswith("file"):
        if not arguments:
            raise ExpressionError(f"{name}() needs a file")
        path = ("--", show(arguments.pop(0)))
        what = what.removeprefix("file")
    if what not in _VCS_FIELDS:
        raise ExpressionError(f"there is no function {name!r}")
    found = git and git.run("log", "-1", f"--format={_VCS_FIELDS[what]}", *path)
    if not found:
        return _UNKNOWN
    if what == "identifier":
        return found[: max(4, int(number(0, 40)))]
    if what == "commitdate":
        return _styled(datetime.fromtimestamp(int(found), UTC).date(), text(0, "ISO"))
    return found
