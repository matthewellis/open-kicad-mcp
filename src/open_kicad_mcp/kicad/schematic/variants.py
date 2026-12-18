# SPDX-License-Identifier: Apache-2.0
"""KiCad 10 assembly variants (A-SCH-71).

The project file lists the variants. What a variant changes is stored in the entry that a symbol
or sheet box has for each use of its sheet::

    (path "/..." (reference "R1") (unit 1)
      (variant (name "Lite") (dnp yes) (field (name "Value") (value "4k7"))))
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, TypeAlias, cast

from ...errors import ErrorKind, OkmError
from ..json_file import Json
from ..sexpr import Node, build, sym
from .embedding import property_name
from .hierarchy import Hierarchy, SheetInstance, node_property
from .instances import instance_entries
from .sheet_uses import entries_of

Flag: TypeAlias = Literal["dnp", "exclude_from_sim", "in_bom", "on_board", "in_pos_files"]
#: In the order KiCad writes them, with the value of a symbol that does not say.
FLAGS: dict[Flag, bool] = {
    "dnp": False,
    "exclude_from_sim": False,
    "in_bom": True,
    "on_board": True,
    "in_pos_files": True,
}
#: What a whole sheet can have. In a variant KiCad 10.0.6 ignores its ``on_board``, and drops it
#: when it saves the file.
SHEET_FLAGS: tuple[Flag, ...] = ("dnp", "exclude_from_sim", "in_bom", "on_board")
DEFAULT_NAME = "< Default >"


# The project's list -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Variant:
    name: str
    description: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict[str, Any])


def registered(project: Json) -> list[Variant]:
    """The variants in the content of a ``.kicad_pro``."""
    schematic: Any = project.get("schematic", {})
    if not isinstance(schematic, dict):
        raise _malformed("schematic is not an object")
    listed: Any = cast(Json, schematic).get("variants", [])
    if not isinstance(listed, list):
        raise _malformed("schematic.variants is not a list")
    found: list[Variant] = []
    for item in cast("list[Any]", listed):
        row = cast(Json, item) if isinstance(item, dict) else {}
        name, description = row.get("name"), row.get("description", "")
        if not isinstance(name, str) or not isinstance(description, str):
            raise _malformed("a variant has no name, or a description that is not text")
        extra = {k: v for k, v in row.items() if k not in ("name", "description")}
        found.append(Variant(name, description, extra))
    return found


def _malformed(why: str) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"The project's variants cannot be read: {why}.",
        field="project",
        reason="malformed_variants",
    )


def register(project: Json, name: str, description: str | None) -> Variant:
    """Add a variant to the content of a project file."""
    problem = None
    if not name or name != name.strip() or not name.isprintable():
        problem = "needs printable text without spaces around it"
    elif name.startswith("-"):
        problem = "cannot start with '-': kicad-cli would take it for an option"
    elif name.casefold() == DEFAULT_NAME.casefold():
        problem = "is the name of the base design"
    if problem:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The variant name {name!r} {problem}.",
            field="name",
            reason="bad_name",
        )
    known = registered(project)
    if same := next((v for v in known if v.name.casefold() == name.casefold()), None):
        raise OkmError(
            ErrorKind.CONFLICT,
            f"The project already has a variant named {same.name}.",
            reason="variant_exists",
            name=same.name,
        )
    row = {"name": name} | ({"description": description} if description is not None else {})
    schematic = cast(Json, project.setdefault("schematic", {}))
    cast("list[Json]", schematic.setdefault("variants", [])).append(row)
    return Variant(name, description or "")


def find_registered(project: Json, name: str) -> Variant:
    known = registered(project)
    found = next((v for v in known if v.name == name), None)
    if found is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The project has no variant named {name!r}.",
            what="variant",
            name=name,
            registered=[v.name for v in known],
        )
    return found


# Clauses ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Overrides:
    """What one variant changes in one use of a symbol or sheet. What is missing is inherited."""

    flags: Mapping[Flag, bool] = field(default_factory=dict[Flag, bool])
    fields: Mapping[str, str] = field(default_factory=dict[str, str])


def clauses(entry: Node, name: str) -> list[Node]:
    return [c for c in entry.find_all("variant") if c.value_of("name") == name]


def clause_problems(entry: Node, name: str) -> list[str]:
    """Why KiCad and this reader could understand an entry's data of a variant differently."""
    found = clauses(entry, name)
    problems = [f"has {len(found)} entries for the variant"] if len(found) > 1 else []
    for clause in found:
        seen: set[str] = set()
        for item in clause.nodes():
            head, value = item.head, item.get(0)
            key = head if head != "field" else f"field {item.value_of('name')}"
            if key in seen:
                problems.append(f"sets {key} twice")
            seen.add(key)
            if head in FLAGS:
                if value not in ("yes", "no"):
                    problems.append(f"has {head} set to {value!r}")
            elif head == "field":
                if item.value_of("name") is None or item.value_of("value") is None:
                    problems.append("has a field without a name or value")
            elif head != "name":
                problems.append(f"has an unknown entry ({head} ...)")
    return problems


def overrides(entry: Node, name: str) -> Overrides:
    """Read the data of a variant; malformed data is refused."""
    if problems := clause_problems(entry, name):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The entry {entry.get(0)} {problems[0]}.",
            reason="malformed_variant_data",
            problems=problems,
        )
    for clause in clauses(entry, name):
        flags: dict[Flag, bool] = {
            head: value == "yes" for head in FLAGS if (value := clause.value_of(head)) is not None
        }
        fields = {
            f.value_of("name") or "": f.value_of("value") or "" for f in clause.find_all("field")
        }
        return Overrides(flags, fields)
    return Overrides()


def base_flag(item: Node, head: Flag) -> bool:
    flag = item.find(head)
    return FLAGS[head] if flag is None else flag.get(0, "yes") != "no"


def set_overrides(
    item: Node,
    entry: Node,
    name: str,
    *,
    flags: Mapping[Flag, bool | None] | None = None,
    fields: Mapping[str, str | None] | None = None,
    reset: bool = False,
) -> None:
    """Change the data of a variant in one entry of ``item``.

    What equals the base value is not stored, and a clause that is left empty is removed.
    """
    overrides(entry, name)  # refuses malformed data
    clause = next(iter(clauses(entry, name)), None)
    if reset:
        if clause is not None:
            entry.remove(clause)
        return
    added = clause is None
    if clause is None:
        clause = build("variant", build("name", name))
    for head, value in (flags or {}).items():
        old = clause.find(head)
        if value is None or value == base_flag(item, head):
            if old is not None:
                clause.remove(old)
        elif old is not None:
            old.set(0, sym("yes" if value else "no"))
        else:
            earlier = ("name", *list(FLAGS)[: list(FLAGS).index(head)])
            clause.insert_after(
                [n for n in clause.nodes() if n.head in earlier][-1], build(head, value)
            )
    for key, text in (fields or {}).items():
        old = next((f for f in clause.find_all("field") if f.value_of("name") == key), None)
        if text is None or text == node_property(item, key):
            if old is not None:
                clause.remove(old)
        elif old is not None:
            old.set_child("value", text)
        else:
            clause.append(build("field", build("name", key), build("value", text)))
    empty = all(node.head == "name" for node in clause.nodes())
    if added and not empty:
        entry.append(clause)
    elif empty and not added:
        entry.remove(clause)


# The whole design -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Diagnostic:
    code: Literal[
        "unregistered_variant_in_schematic",
        "orphaned_override",
        "inconsistent_units",
        "unverified",
    ]
    message: str
    reference: str | None = None
    sheet_file: str | None = None


def _items(sheet: Node) -> Iterator[tuple[Node, str]]:
    """Symbols and sheet boxes with what to call them."""
    for symbol in sheet.find_all("symbol"):
        yield symbol, node_property(symbol, "Reference")
    for box in sheet.find_all("sheet"):
        yield box, f"sheet {node_property(box, 'Sheetname', 'Sheet name')}"


def diagnose(design: Hierarchy, names: set[str]) -> list[Diagnostic]:
    """Variant data that no variant or no use of a sheet reaches, and sheets that were not read."""
    found = [Diagnostic("unverified", p.message, sheet_file=str(p.parent)) for p in design.problems]
    for path, file in design.files.items():
        uses = {use.uuid_path for use in design.uses(path)}
        for item, label in _items(file.root):
            for at, entry, project in entries_of(item):
                stored = sorted({c.value_of("name") or "" for c in entry.find_all("variant")})
                own = project.get(0) == design.project_name
                if not stored or not (own or at.split("/")[1:2] == [design.root.uuid]):
                    continue
                where = {"reference": label, "sheet_file": str(path)}
                if at not in uses:
                    text = f"{label} has variant data for a use of {path.name} that is gone: {at}."
                    found.append(Diagnostic("orphaned_override", text, **where))
                for name in stored:
                    if name not in names:
                        text = f"{label} has data for {name!r}, which the project does not list."
                        found.append(Diagnostic("unregistered_variant_in_schematic", text, **where))
    return found


@dataclass(frozen=True)
class ResolvedPart:
    """One placed unit in one use of its sheet, with a variant applied."""

    reference: str
    sheet: SheetInstance
    unit: int
    value: str
    footprint: str
    fields: Mapping[str, str]
    flags: Mapping[Flag, bool]
    #: The values and flags that the variant changes.
    overridden: tuple[str, ...]


def resolve(design: Hierarchy, name: str) -> tuple[list[ResolvedPart], list[Diagnostic]]:
    """Every part with a variant applied, also the flags of the sheets around it."""
    around = _sheet_flags(design, name)
    parts: list[ResolvedPart] = []
    for use in design.instances:
        outer_base, outer = around[use.uuid_path]
        for symbol in use.root.find_all("symbol"):
            entries = dict(instance_entries(symbol, design.project_name))
            entry = entries.get(use.uuid_path)
            reference = (entry.value_of("reference") if entry is not None else None) or (
                node_property(symbol, "Reference")
            )
            if reference.startswith("#"):
                continue
            change = overrides(entry, name) if entry is not None else Overrides()
            texts = {property_name(p): p.get(1) or "" for p in symbol.find_all("property")}
            texts.pop("Reference", None)
            new = texts | dict(change.fields)
            own: dict[Flag, bool] = {f: base_flag(symbol, f) for f in FLAGS}
            base, flags = _merge(own, outer_base), _merge({**own, **change.flags}, outer)
            unit = (entry.value_of("unit") if entry is not None else None) or (
                symbol.value_of("unit") or "1"
            )
            parts.append(
                ResolvedPart(
                    reference=reference,
                    sheet=use,
                    unit=int(unit) if unit.isdecimal() else 1,
                    value=new.pop("Value", ""),
                    footprint=new.pop("Footprint", ""),
                    fields=new,
                    flags=flags,
                    overridden=(
                        *(k for k, v in change.fields.items() if texts.get(k) != v),
                        *(f for f in FLAGS if flags[f] != base[f]),
                    ),
                )
            )
    return parts, _unequal_units(parts)


def _merge(own: Mapping[Flag, bool], outer: Mapping[Flag, bool]) -> dict[Flag, bool]:
    """A part is left out if it or a sheet around it says so."""
    return {f: (own[f] or outer[f]) if not FLAGS[f] else (own[f] and outer[f]) for f in own}


def _sheet_flags(
    design: Hierarchy, name: str
) -> dict[str, tuple[dict[Flag, bool], dict[Flag, bool]]]:
    """For each use of a sheet, what the boxes around it say: in the base design and the variant."""
    uses = {use.uuid_path: use for use in design.instances}
    found: dict[str, tuple[dict[Flag, bool], dict[Flag, bool]]] = {}
    for path in sorted(uses, key=len):  # a sheet comes after the sheet that holds it
        use = uses[path]
        if use.box is None or use.parent is None:
            found[path] = (dict(FLAGS), dict(FLAGS))
            continue
        own = dict(FLAGS)
        own.update({f: base_flag(use.box, f) for f in SHEET_FLAGS})
        entry = dict(instance_entries(use.box, design.project_name)).get(use.parent)
        change = dict(overrides(entry, name).flags) if entry is not None else {}
        change.pop("on_board", None)
        base, variant = found[use.parent]
        found[path] = (_merge(own, base), _merge({**own, **change}, variant))
    return found


def _unequal_units(parts: list[ResolvedPart]) -> list[Diagnostic]:
    first: dict[str, ResolvedPart] = {}
    found: dict[str, Diagnostic] = {}
    for part in parts:
        other = first.setdefault(part.reference, part)
        same = (part.value, part.footprint, part.flags) == (
            other.value,
            other.footprint,
            other.flags,
        )
        if not same and not part.reference.endswith("?"):
            text = f"The units of {part.reference} disagree about their values or flags."
            file = str(part.sheet.path)
            found[part.reference] = Diagnostic("inconsistent_units", text, part.reference, file)
    return list(found.values())
