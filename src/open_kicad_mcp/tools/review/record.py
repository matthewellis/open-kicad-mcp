# SPDX-License-Identifier: Apache-2.0
"""The design requirements record: its schema, its validation and its file (A-REV-09)."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, TypeAlias, cast

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.projects import ProjectFiles
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path

Json = dict[str, Any]


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


Id = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.\-]{1,64}$")]
Text = Annotated[str, StringConstraints(min_length=1)]
Amount = Annotated[float, Field(ge=0)]


class Block(_Part):
    id: Id
    title: str
    description: str | None = None
    references: list[Text] = []


class Port(_Part):
    id: Id
    block: Id
    net: Text
    direction: Literal["input", "output", "bidirectional", "power_in", "power_out", "passive"]
    peer: Id | None = None
    description: str | None = None


class Load(_Part):
    reference: Text
    typical_ma: Amount | None = None
    max_ma: Amount


class Rail(_Part):
    id: Id
    net: Text
    nominal_v: float
    tolerance_pct: Amount = 5
    source_reference: Text | None = None
    capacity_ma: Amount | None = None
    loads: list[Load] = []


class Ratings(_Part):
    voltage_v: Amount | None = None
    current_a: Amount | None = None
    power_w: Amount | None = None


class Component(_Part):
    reference: Text
    role: str
    ratings: Ratings | None = None
    notes: str | None = None


class PinDisposition(_Part):
    reference: Text
    pin: Text
    disposition: Literal["intentionally_unconnected", "reserved", "test_only", "tied_off"]
    reason: str


class NetTarget(_Part):
    kind: Literal["net"]
    name: Text


class ComponentTarget(_Part):
    kind: Literal["component"]
    reference: Text


class PinTarget(_Part):
    kind: Literal["pin"]
    reference: Text
    pin: Text


class BlockTarget(_Part):
    kind: Literal["block"]
    id: Id


class RailTarget(_Part):
    kind: Literal["rail"]
    id: Id


class PortTarget(_Part):
    kind: Literal["port"]
    id: Id


Target: TypeAlias = NetTarget | ComponentTarget | PinTarget | BlockTarget | RailTarget | PortTarget


class Limit(_Part):
    quantity: Text
    comparator: Literal["lt", "le", "ge", "gt"]
    value: float
    unit: str


class Evidence(_Part):
    kind: Literal["tool_result", "document", "measurement", "note"]
    ref: str
    summary: str


class Conclusion(_Part):
    status: Literal["met", "not_met", "unverified", "waived"]
    by: str
    at: str
    evidence: list[Evidence] = []
    subject_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class Requirement(_Part):
    id: Id
    text: str
    kind: Literal["limit", "connectivity", "presence", "note"]
    targets: list[Annotated[Target, Field(discriminator="kind")]] = []
    limit: Limit | None = None
    conclusion: Conclusion | None = None


class Requirements(_Part):
    format: Literal["okm.requirements"]
    version: Literal[1]
    project: str | None = None
    blocks: list[Block] = []
    ports: list[Port] = []
    rails: list[Rail] = []
    components: list[Component] = []
    pin_dispositions: list[PinDisposition] = []
    requirements: list[Requirement] = []


class Problem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(description="JSON pointer into the record.")
    reason: str


# Validation ---------------------------------------------------------------------------------------


def pointer(*parts: object) -> str:
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def check_record(record: Any) -> tuple[Requirements | None, list[Problem]]:
    """The record, and everything that is wrong with it. An invalid record is None."""
    problems = [Problem(path=p, reason="The key appears twice.") for p in _duplicates(record, ())]
    parsed = None
    try:
        parsed = Requirements.model_validate(record)
    except ValidationError as exc:
        for error in exc.errors(include_url=False, include_context=False):
            path = _pointer_to(record, error["loc"])
            known = error["type"] != "extra_forbidden"
            reason = error["msg"] if known else "This key is not part of the record."
            problems.append(Problem(path=path, reason=reason))
    if isinstance(record, dict):
        problems += _references(cast(Json, record))
    problems.sort(key=lambda p: p.path)
    return (None if problems else parsed), problems


def _pointer_to(record: Any, location: tuple[int | str, ...]) -> str:
    """The pointer for a place that pydantic names, which also names the kind of a target."""
    parts: list[int | str] = []
    node = record
    for i, part in enumerate(location):
        if isinstance(node, dict) and part not in node and i < len(location) - 1:
            continue
        parts.append(part)
        if isinstance(node, dict):
            node = cast(Json, node).get(str(part))
        elif isinstance(node, list) and isinstance(part, int):
            node = cast("list[Any]", node)[part]
    return pointer(*parts)


def _rows(record: Json, name: str) -> Iterator[tuple[int, Json]]:
    """The objects of a section, whatever else is wrong with the record."""
    listed = record.get(name)
    if isinstance(listed, list):
        for i, row in enumerate(cast("list[Any]", listed)):
            if isinstance(row, dict):
                yield i, cast(Json, row)


def _references(record: Json) -> Iterator[Problem]:
    """Repeated ids and names of things that the record does not have."""
    ids: dict[str, set[str]] = {}
    for section in ("blocks", "ports", "rails", "requirements"):
        seen: set[str] = set()
        others = set[str]().union(*ids.values()) if section == "requirements" else set[str]()
        for i, row in _rows(record, section):
            name = row.get("id")
            if not isinstance(name, str):
                continue
            if name in seen or name in others:
                yield Problem(
                    path=pointer(section, i, "id"), reason=f"The id {name!r} is used already."
                )
            seen.add(name)
        ids[section] = seen

    for i, port in _rows(record, "ports"):
        block, peer = port.get("block"), port.get("peer")
        if isinstance(block, str) and block not in ids["blocks"]:
            yield Problem(path=pointer("ports", i, "block"), reason=f"No block has the id {block}.")
        if isinstance(peer, str):
            path = pointer("ports", i, "peer")
            if peer == port.get("id"):
                yield Problem(path=path, reason="The port names itself as its peer.")
            elif peer not in ids["ports"]:
                yield Problem(path=path, reason=f"No port has the id {peer}.")

    owner: dict[str, int] = {}
    for i, block in _rows(record, "blocks"):
        members = block.get("references")
        for j, reference in enumerate(
            cast("list[Any]", members) if isinstance(members, list) else []
        ):
            if not isinstance(reference, str):
                continue
            if owner.setdefault(reference, i) != i:
                path = pointer("blocks", i, "references", j)
                yield Problem(path=path, reason=f"{reference} belongs to another block already.")

    for i, requirement in _rows(record, "requirements"):
        for j, target in _rows(requirement, "targets"):
            kind, name = target.get("kind"), target.get("id")
            if (
                kind in ("block", "rail", "port")
                and isinstance(name, str)
                and name not in ids[f"{kind}s"]
            ):
                path = pointer("requirements", i, "targets", j, "id")
                yield Problem(path=path, reason=f"No {kind} has the id {name}.")
        conclusion = requirement.get("conclusion")
        when = cast(Json, conclusion).get("at") if isinstance(conclusion, dict) else None
        if isinstance(when, str) and not _is_rfc3339(when):
            path = pointer("requirements", i, "conclusion", "at")
            yield Problem(path=path, reason="Not an RFC 3339 time, such as 2026-01-31T09:30:00Z.")


def _is_rfc3339(text: str) -> bool:
    if not re.fullmatch(
        r"\d{4}-\d\d-\d\d[Tt ]\d\d:\d\d:\d\d(\.\d+)?([Zz]|[+-]\d\d:\d\d)", text, re.ASCII
    ):
        return False
    try:
        # A leap second is a valid time that datetime does not know.
        datetime.fromisoformat(re.sub(r"(:\d\d):60", r"\1:59", text).upper())
    except ValueError:
        return False
    return True


# The file -----------------------------------------------------------------------------------------


class _Object(dict[str, Any]):
    """A JSON object that remembers the keys it was given twice."""

    repeated: tuple[str, ...] = ()


def _object(pairs: list[tuple[str, Any]]) -> _Object:
    found = _Object(pairs)
    if len(found) < len(pairs):
        keys = [key for key, _ in pairs]
        found.repeated = tuple(dict.fromkeys(k for k in keys if keys.count(k) > 1))
    return found


def _duplicates(node: Any, path: tuple[object, ...]) -> Iterator[str]:
    if isinstance(node, _Object):
        yield from (pointer(*path, key) for key in node.repeated)
    if isinstance(node, dict):
        for key, value in cast(Json, node).items():
            yield from _duplicates(value, (*path, key))
    elif isinstance(node, list):
        for i, value in enumerate(cast("list[Any]", node)):
            yield from _duplicates(value, (*path, i))


def parse(data: bytes, path: Path) -> Any:
    """Strict JSON: no NaN, no infinity. Repeated keys are found by :func:`check_record`."""
    text = ""

    def number(literal: str) -> float:
        value = float(literal)
        if not math.isfinite(value):
            raise json.JSONDecodeError(f"{literal} is not a JSON number", text, text.find(literal))
        return value

    line = column = None
    try:
        text = data.decode("utf-8-sig")
        return json.loads(
            text, object_pairs_hook=_object, parse_constant=number, parse_float=number
        )
    except json.JSONDecodeError as exc:
        detail, line, column = exc.msg, exc.lineno, exc.colno
    except UnicodeDecodeError:
        detail = "it is not UTF-8 text"
    except (RecursionError, ValueError):
        detail = "it is nested too deeply or holds a number that is too long"
    where = f" at line {line}, column {column}" if line else ""
    raise OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"{path.name} is not valid JSON: {detail}{where}.",
        reason="malformed_json",
        path=str(path),
        line=line,
        column=column,
    )


def canonical(record: Json) -> bytes:
    """The bytes that are written: the given key order, two spaces, a newline at the end."""
    text = json.dumps(record, indent=2, ensure_ascii=False, allow_nan=False)
    try:
        return (text + "\n").encode()
    except UnicodeEncodeError as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "The record holds text that is not valid Unicode.",
            field="record",
            reason="invalid_text",
        ) from exc


@dataclass(frozen=True)
class RecordFile:
    path: Path
    data: bytes | None

    @property
    def sha256(self) -> str | None:
        return None if self.data is None else hashlib.sha256(self.data).hexdigest()


def record_file(files: ProjectFiles, ctx: ToolContext) -> RecordFile:
    # Resolving again catches an .okm symlink that leads outside the allowed roots.
    path = resolve_path(str(files.directory / ".okm" / "requirements.json"), ctx.settings)
    try:
        return RecordFile(path, path.read_bytes())
    except FileNotFoundError:
        return RecordFile(path, None)
    except OSError as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path} cannot be read: {exc.strerror}.",
            reason="unreadable",
            path=str(path),
        ) from exc
