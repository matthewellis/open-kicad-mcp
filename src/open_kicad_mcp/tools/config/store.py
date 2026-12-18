# SPDX-License-Identifier: Apache-2.0
"""Preference files: schema, loading, merging and key-path edits (A-CFG-01 to A-CFG-04)."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.safety import atomic_write, document_lock

SCHEMA_VERSION = 1
Json = dict[str, Any]

DEFAULTS: Json = {
    "schema_version": SCHEMA_VERSION,
    "fab_constraints": {
        "fab_house": None,
        "layer_count": 2,
        "board_thickness_mm": 1.6,
        "min_track_width_mm": 0.15,
        "min_clearance_mm": 0.15,
        "min_via_drill_mm": 0.3,
        "min_via_diameter_mm": 0.6,
        "min_annular_ring_mm": 0.13,
        "min_hole_to_hole_mm": 0.5,
        "copper_weight_oz": 1,
        "surface_finish": None,
    },
    "preferred_manufacturers": [],
    "preferred_distributors": [],
    "default_passives": {
        "decoupling_capacitor": {"value": "100nF", "package": "0402", "rating": "16V X7R"},
        "bulk_capacitor": {"value": "10uF", "package": "0805", "rating": "16V X5R"},
        "pull_up_resistor": {"value": "10k", "package": "0402"},
        "pull_down_resistor": {"value": "10k", "package": "0402"},
    },
    "naming_conventions": {"ground_net": "GND", "power_net_prefix": ""},
    "sourcing": {
        "approved_vendor_list": [],
        "derating": {
            "capacitor": {"voltage": 0.8},
            "resistor": {"power": 0.6},
            "diode": {"forward_current": 0.8, "reverse_voltage": 0.8},
            "inductor": {"current": 0.8},
            "led": {"forward_current": 0.8},
            "mosfet": {"drain_current": 0.8, "drain_source_voltage": 0.8},
            "regulator": {"output_current": 0.8, "power": 0.7},
            "connector": {"current": 0.8},
        },
    },
    "design_guidelines": [],
}


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _is_text(value: Any) -> bool:
    return isinstance(value, str)


def _text_or_null(value: Any) -> bool:
    return value is None or _is_text(value)


def _positive(value: Any) -> bool:
    return _is_number(value) and value > 0


def _not_negative(value: Any) -> bool:
    return _is_number(value) and value >= 0


def _texts(value: Any) -> bool:
    return isinstance(value, list) and all(_is_text(v) for v in cast("list[Any]", value))


def _record(value: Any, required: set[str], optional: set[str]) -> bool:
    if not isinstance(value, dict):
        return False
    record = cast(Json, value)
    return required <= record.keys() <= required | optional and all(map(_is_text, record.values()))


def _vendors(value: Any) -> bool:
    return isinstance(value, list) and all(
        _record(v, {"manufacturer"}, {"part_number", "notes"}) for v in cast("list[Any]", value)
    )


def _guideline(value: Any) -> bool:
    if isinstance(value, str):
        return 1 <= len(value.strip()) <= 2000
    if not isinstance(value, dict):
        return False
    entry = cast(Json, value)
    tags = entry.get("tags", [])
    return (
        entry.keys() <= {"id", "text", "tags", "added_at"}
        and _is_text(entry.get("id"))
        and _is_text(entry.get("text"))
        and 1 <= len(entry["text"].strip()) <= 2000
        and _texts(tags)
        and all(1 <= len(tag) <= 40 for tag in tags)
        and _text_or_null(entry.get("added_at"))
    )


def _guidelines(value: Any) -> bool:
    return isinstance(value, list) and all(map(_guideline, cast("list[Any]", value)))


Check = tuple[Callable[[Any], bool], str]
_POSITIVE: Check = (_positive, "a number above 0")
_NOT_NEGATIVE: Check = (_not_negative, "a number of 0 or more")
_FAB: dict[str, Check] = {
    "fab_house": (
        lambda v: v is None or (_is_text(v) and v == v.lower() and bool(v)),
        "lower-case text or null",
    ),
    "layer_count": (
        lambda v: isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 64,
        "a whole number from 1 to 64",
    ),
    "board_thickness_mm": _POSITIVE,
    "min_track_width_mm": _POSITIVE,
    "min_clearance_mm": _POSITIVE,
    "min_via_drill_mm": _POSITIVE,
    "min_via_diameter_mm": _POSITIVE,
    "min_annular_ring_mm": _NOT_NEGATIVE,
    "min_hole_to_hole_mm": _NOT_NEGATIVE,
    "copper_weight_oz": _POSITIVE,
    "surface_finish": (_text_or_null, "text or null"),
}
#: Known keys; "*" matches any name.
SCHEMA: dict[str, Check] = {
    "schema_version": (lambda v: isinstance(v, int) and not isinstance(v, bool), "a whole number"),
    **{f"fab_constraints.{key}": check for key, check in _FAB.items()},
    "preferred_manufacturers": (_texts, "a list of text"),
    "preferred_distributors": (_texts, "a list of text"),
    "default_passives.*": (
        lambda v: _record(v, {"value", "package"}, {"rating", "notes"}),
        "an object with text fields value, package and optionally rating and notes",
    ),
    "naming_conventions.ground_net": (_is_text, "text"),
    "naming_conventions.power_net_prefix": (_is_text, "text"),
    "sourcing.approved_vendor_list": (_vendors, "a list of {manufacturer, part_number?, notes?}"),
    "sourcing.derating.*.*": (lambda v: _positive(v) and v <= 1, "a number above 0, up to 1"),
    "design_guidelines": (_guidelines, "a list of guideline objects"),
}
_PATTERNS = [(key.split("."), check) for key, check in SCHEMA.items()]


def _matches(pattern: list[str], path: tuple[str, ...]) -> bool:
    return all(p in ("*", s) for p, s in zip(pattern, path, strict=False))


def inspect(data: Json) -> tuple[list[tuple[str, str]], list[str]]:
    """Return the schema violations as (key path, expectation), and the unknown key paths."""
    violations: list[tuple[str, str]] = []
    unknown: list[str] = []

    def walk(node: Json, path: tuple[str, ...]) -> None:
        for key, value in node.items():
            here = (*path, key)
            dotted = ".".join(here)
            leaf = [c for p, c in _PATTERNS if len(p) == len(here) and _matches(p, here)]
            branch = any(len(p) > len(here) and _matches(p, here) for p, _ in _PATTERNS)
            if leaf:
                accepts, expected = leaf[0]
                if not accepts(value):
                    violations.append((dotted, expected))
            elif not branch:
                unknown.append(dotted)
            elif isinstance(value, dict):
                walk(cast(Json, value), here)
            else:
                violations.append((dotted, "an object"))

    walk(data, ())
    return violations, unknown


def via_conflict(data: Json) -> bool:
    fab = data.get("fab_constraints")
    if not isinstance(fab, dict):
        return False
    drill, diameter = (cast(Json, fab).get(k) for k in ("min_via_drill_mm", "min_via_diameter_mm"))
    return (
        _is_number(drill) and _is_number(diameter) and cast(float, diameter) <= cast(float, drill)
    )


def _unusable(path: Path, reason: str, **fields: Any) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_CONFIGURATION,
        "The preference file cannot be used; fix it by hand or set a valid value.",
        reason=reason,
        path=str(path),
        **fields,
    )


def normalise_text(text: str) -> str:
    return " ".join(text.split())


def guideline_id(text: str, taken: dict[str, str]) -> str:
    """An id derived from the text, so a bare string entry always reads back with the same id."""
    counter = 0
    while True:
        seed = normalise_text(text) + (f"\0{counter}" if counter else "")
        identifier = "g-" + hashlib.sha256(seed.encode()).hexdigest()[:8]
        if identifier not in taken:
            return identifier
        counter += 1


def guideline_objects(entries: list[Any]) -> list[Json]:
    taken = {e["id"]: e["text"] for e in entries if isinstance(e, dict)}
    result: list[Json] = []
    for given in entries:
        entry = given
        if isinstance(given, str):
            entry = {"id": guideline_id(given, taken), "text": given.strip()}
            taken[entry["id"]] = entry["text"]
        result.append(cast(Json, entry))
    return result


@dataclass
class Preferences:
    path: Path
    data: Json
    raw: bytes | None
    unknown: list[str] = field(default_factory=list[str])

    @property
    def revision(self) -> str | None:
        return None if self.raw is None else file_revision(self.raw)


def load(path: Path, *, tolerate_schema: bool = False) -> Preferences:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return Preferences(path, {}, None)
    except OSError as exc:
        raise _unusable(path, f"unreadable: {exc.strerror}") from exc
    try:
        data: Any = json.loads(raw.decode("utf-8-sig"))
    except json.JSONDecodeError as exc:
        reason = f"malformed_json: {exc.msg} at line {exc.lineno}, column {exc.colno}"
        raise _unusable(path, reason) from exc
    except (UnicodeDecodeError, RecursionError) as exc:
        raise _unusable(path, "malformed_json: the file is not readable JSON text") from exc
    if not isinstance(data, dict):
        raise _unusable(path, "not_an_object: the file must hold a JSON object")
    document = cast(Json, data)
    version = document.get("schema_version", SCHEMA_VERSION)
    if isinstance(version, int) and version > SCHEMA_VERSION:
        raise _unusable(path, f"unsupported_schema_version: {version}")
    violations, unknown = inspect(document)
    if violations and not tolerate_schema:
        key, expected = violations[0]
        raise _unusable(path, f"schema_violation: {key} must be {expected}", field=key)
    if via_conflict(document) and not tolerate_schema:
        key = "fab_constraints.min_via_diameter_mm"
        reason = f"schema_violation: {key} must exceed min_via_drill_mm"
        raise _unusable(path, reason, field=key)
    if not violations:
        _normalise_guidelines(document)
    return Preferences(path, document, raw, unknown)


def _normalise_guidelines(document: Json) -> None:
    if isinstance(entries := document.get("design_guidelines"), list):
        document["design_guidelines"] = guideline_objects(cast("list[Any]", entries))


def merge(base: Json, over: Json) -> Json:
    result = copy.deepcopy(base)
    for key, value in over.items():
        current = result.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            result[key] = merge(cast(Json, current), cast(Json, value))
        else:
            result[key] = copy.deepcopy(value)
    return result


def leaves(data: Json, prefix: str = "") -> Iterator[str]:
    for key, value in data.items():
        if isinstance(value, dict) and value:
            yield from leaves(cast(Json, value), f"{prefix}{key}.")
        else:
            yield prefix + key


def save(prefs: Preferences, data: Json, expected_revision: str | None, lock_dir: Path) -> bool:
    """Write ``data`` if it changes the file; refuse when the file is not the one that was read."""
    if expected_revision is not None and expected_revision != prefs.revision:
        raise OkmError(
            ErrorKind.CONFLICT,
            "The file changed since it was read.",
            reason="revision_mismatch",
            paths=[str(prefs.path)],
        )
    data["schema_version"] = SCHEMA_VERSION
    raw = (json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()
    if raw == prefs.raw:
        return False
    with document_lock(prefs.path, lock_dir):
        atomic_write(
            prefs.path,
            raw,
            expected_revision=prefs.revision,
            must_not_exist=prefs.raw is None,
        )
    return True


_SEGMENT = re.compile(r"[A-Za-z0-9_-]{1,64}")


def edit(data: Json, key_path: str, value: Any, unset: bool) -> bool:
    """Set or remove one key in place; report whether anything changed."""
    segments = key_path.split(".")
    if len(segments) > 8 or not all(_SEGMENT.fullmatch(s) for s in segments):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "key_path must be 1 to 8 dot-separated names of letters, digits, _ or -.",
            field="key_path",
            reason="bad_key_path",
        )
    if unset:
        node: Any = data
        for segment in segments[:-1]:
            if isinstance(node, dict) and segment not in node:
                return False
            node = _child(cast(Json, node), segment)
        return cast(Json, node).pop(segments[-1], _ABSENT) is not _ABSENT
    node = data
    for segment in segments[:-1]:
        node.setdefault(segment, {})
        node = _child(node, segment)
    changed = json.dumps(node.get(segments[-1], _MISSING)) != json.dumps(value)
    node[segments[-1]] = value
    return changed


_ABSENT = object()
_MISSING = "\0missing"


def _child(node: Json, segment: str) -> Json:
    child = node[segment]
    if not isinstance(child, dict):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{segment} already holds a value that is not an object.",
            field="key_path",
            reason="path_through_non_object",
        )
    return cast(Json, child)


def validate_write(data: Json) -> list[str]:
    """Check a document before it is written; return its unknown keys."""
    violations, unknown = inspect(data)
    if not violations and via_conflict(data):
        violations = [("fab_constraints.min_via_diameter_mm", "larger than min_via_drill_mm")]
    if violations:
        key, expected = violations[0]
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{key} must be {expected}.",
            field=key,
            reason="schema_violation",
        )
    _normalise_guidelines(data)
    return unknown


def new_guideline(text: str, tags: list[str], existing: list[Json]) -> Json:
    taken = {e["id"]: e["text"] for e in existing}
    stamp = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    entry: Json = {"id": guideline_id(text, taken), "text": normalise_text(text), "added_at": stamp}
    if tags:
        entry["tags"] = tags
    return entry
