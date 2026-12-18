# SPDX-License-Identifier: Apache-2.0
"""Conditions of custom rules for two pieces of copper, as far as a file can tell (A-INV-VER-01).

The answer is true, false or unknown. Unknown comes with the reason, and a caller must never take
it for "does not apply". KiCad's own DRC stays the authority.

Checked with kicad-cli 9.0.6 and 10.0.6: ``||`` binds tighter than ``&&``, text is compared
without case and with ``*`` and ``?``, and an arc's type is Track.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from .custom_rules import FUNCTIONS, KICAD_10_FUNCTIONS
from .netclasses import DEFAULT, NetClasses
from .sexpr import Node

Reason = Literal["unsupported_function", "needs_kicad_geometry"]

_TOKEN = re.compile(
    r"\s*(?:'([^']*)'|((?:\d+\.?\d*|\.\d+))\s*(mm|mil|in|deg)?(?![\w.])|([A-Za-z_]\w*)"
    r"|(==|!=|<=|>=|&&|\|\||[<>!().,+*/-]))"
)
_MM = {"mm": 1.0, "mil": 0.0254, "in": 25.4}
_TYPES = {"track": "Track", "arc": "Track", "via": "Via", "pad": "Pad", "zone": "Zone"}


@dataclass(frozen=True)
class Unknown:
    reason: Reason


#: A missing value. KiCad finds every comparison with it false.
Value = str | float | bool | Unknown | None
GEOMETRY = Unknown("needs_kicad_geometry")
UNSUPPORTED = Unknown("unsupported_function")


@dataclass
class RuleItem:
    """What conditions may ask about one item."""

    node: Node
    kind: str
    net: str | None
    layers: frozenset[str]
    footprint: Node | None = None
    reference: str | None = None  # of the footprint
    #: User names of layers, where a board has any.
    layer_names: dict[str, str] = field(default_factory=dict[str, str])


class _UnreadableError(Exception):
    pass


def evaluate(
    condition: str, a: RuleItem, b: RuleItem, layer: str, classes: NetClasses
) -> bool | Unknown:
    """Whether a rule with this condition applies to the two items, in either order."""
    results: list[bool | Unknown] = []
    for first, second in ((a, b), (b, a)):
        try:
            value = _Parser(condition, first, second, layer, classes).run()
        except _UnreadableError:
            return UNSUPPORTED
        results.append(_truth(value))
    if True in results:
        return True
    return next((r for r in results if isinstance(r, Unknown)), False)


def _truth(value: Value) -> bool | Unknown:
    if isinstance(value, Unknown):
        return value
    return bool(value)


def matches(pattern: str, text: str) -> bool:
    wild = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.fullmatch(wild, text, re.IGNORECASE | re.DOTALL) is not None


class _Parser:
    def __init__(
        self, text: str, a: RuleItem, b: RuleItem, layer: str, classes: NetClasses
    ) -> None:
        self.tokens: list[tuple[str, Any]] = []
        pos, text = 0, text.rstrip()
        while pos < len(text):
            match = _TOKEN.match(text, pos)
            if match is None:
                raise _UnreadableError
            pos = match.end()
            literal, number, unit, word, sign = match.groups()
            if literal is not None:
                self.tokens.append(("text", literal))
            elif number is not None:
                self.tokens.append(("number", (float(number) * _MM.get(unit, 1.0), unit)))
            else:
                self.tokens.append(("word", word) if word is not None else ("sign", sign))
        self.items = {"A": a, "B": b}
        self.layer, self.classes = layer, classes
        self.at = 0

    def run(self) -> Value:
        value = self._all()
        if self.at != len(self.tokens):
            raise _UnreadableError
        return value

    def _take(self, *signs: str) -> str | None:
        if self.at < len(self.tokens) and self.tokens[self.at] in [("sign", s) for s in signs]:
            self.at += 1
            return self.tokens[self.at - 1][1]
        return None

    def _need(self, sign: str) -> None:
        if not self._take(sign):
            raise _UnreadableError

    def _joined(self, sign: str, part: Callable[[], Value], decides: bool) -> Value:
        """Terms of && (decided by False) or || (decided by True)."""
        values = [part()]
        while self._take(sign):
            values.append(part())
        if len(values) == 1:
            return values[0]
        truths = [_truth(v) for v in values]
        if decides in truths:
            return decides
        return next((t for t in truths if isinstance(t, Unknown)), not decides)

    def _all(self) -> Value:
        return self._joined("&&", self._any, False)

    def _any(self) -> Value:
        return self._joined("||", self._compare, True)

    def _compare(self) -> Value:
        left = self._unary()
        sign = self._take("==", "!=", "<=", ">=", "<", ">")
        if self._take("+", "-", "*", "/"):
            raise _UnreadableError
        if sign is None:
            return left
        right = self._unary()
        if self._take("+", "-", "*", "/"):
            raise _UnreadableError
        for side in (left, right):
            if isinstance(side, Unknown):
                return side
        if left is None or right is None:
            return False
        if isinstance(left, str) and isinstance(right, str) and sign in ("==", "!="):
            same = matches(right, left) or matches(left, right)
            return same == (sign == "==")
        if isinstance(left, float) and isinstance(right, float):
            near = abs(left - right) < 5e-7
            return {
                "==": near,
                "!=": not near,
                "<": left < right and not near,
                ">": left > right and not near,
                "<=": left < right or near,
                ">=": left > right or near,
            }[sign]
        return UNSUPPORTED

    def _unary(self) -> Value:
        if self._take("!"):
            truth = _truth(self._unary())
            return truth if isinstance(truth, Unknown) else not truth
        if self._take("("):
            value = self._all()
            self._need(")")
            return value
        if self.at >= len(self.tokens):
            raise _UnreadableError
        kind, value = self.tokens[self.at]
        self.at += 1
        if kind == "text":
            return value
        if kind == "number":
            number, unit = value
            # KiCad counts in nm, so a length without a unit is not what it seems.
            return number if unit in _MM else UNSUPPORTED
        if kind != "word":
            raise _UnreadableError
        if value == "L":
            return self._layer_name(self.layer)
        if value not in ("A", "B", "AB"):
            raise _UnreadableError
        self._need(".")
        kind, name = self.tokens[self.at] if self.at < len(self.tokens) else ("", "")
        if kind != "word":
            raise _UnreadableError
        self.at += 1
        if not self._take("("):
            return UNSUPPORTED if value == "AB" else self._property(self.items[value], name)
        arguments: list[Value] = []
        while not self._take(")"):
            arguments.append(self._unary())
            if not self._take(","):
                self._need(")")
                break
        if value == "AB":
            known = name.lower() in FUNCTIONS
            return GEOMETRY if known else UNSUPPORTED
        return self._function(self.items[value], name.lower(), arguments)

    # What the items say

    def _layer_name(self, layer: str) -> Value:
        return layer if self.items["A"].layer_names.get(layer, layer) == layer else UNSUPPORTED

    def _property(self, item: RuleItem, name: str) -> Value:
        key = name.lower()
        if key == "netname":
            return item.net or ""
        if key == "netclass":
            found = self.classes.classes_of(item.net or "")
            if len(found) > 1:
                return UNSUPPORTED  # KiCad joins the names, and versions differ in how
            return str(found[0].get("name")) if found else DEFAULT
        if key == "type":
            return _TYPES.get(item.kind, UNSUPPORTED)
        if key == "layer":
            if item.kind not in ("track", "arc"):
                return UNSUPPORTED
            return self._layer_name(next(iter(item.layers)))
        if key == "reference":
            return None if item.footprint is None else UNSUPPORTED
        if key == "width" and item.kind in ("track", "arc"):
            return float(item.node.value_of("width") or 0)
        if key == "pad_type" and item.kind == "pad":
            kinds = {"thru_hole": "Through-hole", "smd": "SMD"}
            return kinds.get(item.node.get(1) or "", UNSUPPORTED)
        if key == "hole_size" and item.kind == "via":
            return float(item.node.value_of("drill") or 0)
        return UNSUPPORTED

    def _function(self, item: RuleItem, name: str, arguments: list[Value]) -> Value:
        if name not in FUNCTIONS | KICAD_10_FUNCTIONS:
            return UNSUPPORTED
        if name == "isplated":
            return item.kind == "via" or (item.kind == "pad" and item.node.get(1) == "thru_hole")
        if name == "ismicrovia" and item.kind != "via":
            return False
        if len(arguments) != 1 or not isinstance(arguments[0], str):
            return GEOMETRY
        wanted = arguments[0]
        if name == "hasnetclass":
            names = [str(c.get("name")) for c in self.classes.classes_of(item.net or "")]
            if any(matches(wanted, n) for n in names or [DEFAULT]):
                return True
            # Whether a net in other classes still has the Default class differs by version.
            return UNSUPPORTED if names and matches(wanted, DEFAULT) else False
        if name == "existsonlayer":
            names = {n: item.layer_names.get(n, n) for n in item.layers}
            return any(matches(wanted, n) for pair in names.items() for n in pair)
        part = item.footprint
        if part is None:
            return GEOMETRY if name != "hascomponentclass" else False
        if name == "memberofsheet":
            row = part.value_of("sheetname")
            return GEOMETRY if row is None else matches(wanted, row)
        if name == "hascomponentclass":
            row = part.find("component_classes")
            rows = row.find_all("class") if row is not None else ()
            return any(matches(wanted, n.get(0) or "") for n in rows)
        if name == "memberoffootprint" and matches(wanted, item.reference or ""):
            return True
        return GEOMETRY
