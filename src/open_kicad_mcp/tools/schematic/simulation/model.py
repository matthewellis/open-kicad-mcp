# SPDX-License-Identifier: Apache-2.0
"""set_simulation_model: a symbol's Sim.* fields and its exclude_from_sim flag."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import simulation
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.fields import (
    attributes_of,
    definition_of,
    remove_field,
    require_units,
    set_attribute,
    set_field,
)
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from ..arguments import References
from ..common import SheetEditInput, SheetOutput

Device = Literal[
    "R", "C", "L", "V", "I", "D", "NPN", "PNP", "NJFET", "PJFET", "NMOS", "PMOS", "NMES", "PMES",
    "SW", "TLINE", "XSPICE", "SUBCKT", "SPICE",
]  # fmt: skip


class ModelInput(ToolInput):
    kind: Literal["inferred", "builtin", "spice_library", "ibis", "raw"]
    device: Device | None = None
    type: Annotated[str | None, Field(description="Such as DC, SIN, PULSE or PWL.")] = None
    params: dict[str, str | float] | None = None
    library: Annotated[
        str | None, Field(description="The model file; ${KIPRJMOD}/... is preferred.")
    ] = None
    name: Annotated[str | None, Field(description="Model or subcircuit in the library.")] = None
    ibis_pin: str | None = None
    ibis_model: str | None = None


class SimModelInput(SheetEditInput):
    references: References
    model: Annotated[
        ModelInput | None, Field(description="null removes every Sim.* field (inferred model).")
    ] = None
    pin_map: Annotated[
        dict[str, str] | None,
        Field(description='Symbol pin to model pin, such as {"1": "2", "2": "1"}.'),
    ] = None
    exclude_from_sim: bool | None = None


class SimFields(Record):
    reference: str
    fields: dict[str, str]
    exclude_from_sim: bool


class SimModelOutput(SheetOutput):
    components: list[SimFields]


def _pins(edit: SheetEdit, unit: Node) -> list[str]:
    definition = definition_of(edit.root, unit)
    if definition is None:
        return []
    return list(
        dict.fromkeys(p.value_of("number") or "" for p in definition.walk() if p.head == "pin")
    )


def _library_path(schematic: Path, text: str) -> Path:
    expanded = text.replace("${KIPRJMOD}", str(schematic.parent)).replace(
        "$(KIPRJMOD)", str(schematic.parent)
    )
    path = Path(expanded)
    return path if path.is_absolute() else schematic.parent / path


async def set_simulation_model(args: SimModelInput, ctx: ToolContext) -> SimModelOutput:
    raw = args.model
    model = None
    if raw is not None:
        model = simulation.Model(**{**raw.model_dump(), "params": raw.params or {}})
    wanted = simulation.model_fields(model, args.pin_map)
    if args.model is None and args.pin_map:
        raise simulation.invalid("A pin map needs a model.", "pin_map", "missing_model")

    def plan(edit: SheetEdit) -> list[SimFields]:
        found: list[SimFields] = []
        for reference in dict.fromkeys(args.references):
            units = require_units(edit.root, reference)
            pins = _pins(edit, units[0])
            if args.pin_map and pins:
                unknown = [p for p in args.pin_map if p not in pins]
                if unknown:
                    raise simulation.invalid(
                        f"{reference} has no pin {unknown[0]}.", "pin_map", "unknown_pin"
                    )
            for unit in units:
                if setting_model:
                    for name in simulation.SIM_FIELDS:
                        if name not in wanted:
                            remove_field(unit, name)
                    for name, value in wanted.items():
                        set_field(unit, name, value, edit.info)
                if args.exclude_from_sim is not None:
                    set_attribute(unit, "exclude_from_sim", args.exclude_from_sim, edit.info)
            fields = {
                n: node_property(units[0], n)
                for n in simulation.SIM_FIELDS
                if any(p.get(0) == n for p in units[0].find_all("property"))
            }
            excluded = attributes_of(units[0])["exclude_from_sim"]
            found.append(SimFields(reference=reference, fields=fields, exclude_from_sim=excluded))
            if model is not None and model.library and model.name:
                _check_library(ctx, edit.path, model, len(args.pin_map or pins), reference)
        return found

    # An explicit null model clears the fields; leaving model out keeps them.
    setting_model = bool({"model", "pin_map"} & args.model_fields_set)
    if not setting_model and args.exclude_from_sim is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give model, pin_map or exclude_from_sim.",
            field="model",
            reason="nothing_to_change",
        )
    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return SimModelOutput(**result.fields(), components=result.value)


def _check_library(
    ctx: ToolContext, schematic: Path, model: simulation.Model, pins: int, reference: str
) -> None:
    assert model.library
    assert model.name
    path = _library_path(schematic, model.library)
    checked = simulation.check_library(path, model.name)
    if not checked.found:
        ctx.warn("library_not_found", f"{path} does not exist yet.")
        return
    if model.kind == "spice_library" and model.name.lower() not in (
        n.lower() for n in checked.names
    ):
        ctx.warn("model_not_in_library", f"{path.name} defines no {model.name}.")
    elif checked.ports is not None and pins and checked.ports != pins:
        details: dict[str, Any] = {"ports": checked.ports, "pins": pins}
        ctx.warn(
            "pin_count_mismatch",
            f"{model.name} has {details['ports']} ports but {reference} maps {pins} pins.",
        )
