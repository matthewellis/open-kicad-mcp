# SPDX-License-Identifier: Apache-2.0
"""The audits of a circuit: decoupling, pull-ups and supply rails (A-REV-03 to A-REV-05)."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Annotated

from pydantic import Field

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.board.access import board_path
from open_kicad_mcp.kicad.board.contact import PlacedPad, pads_of
from open_kicad_mcp.kicad.netlist import natural_key
from open_kicad_mcp.kicad.schematic.nets import NetPin, NetView
from open_kicad_mcp.projects import ProjectFiles
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from . import classify
from . import record as rec
from .manufacturing import saved_board
from .model import (
    Audit,
    AuditOutput,
    Circuit,
    Part,
    Place,
    ScopedInput,
    load_circuit,
    warn_if_open,
)

# Decoupling ---------------------------------------------------------------------------------------


class DecouplingInput(ScopedInput):
    include_named_power_pins: bool = Field(
        False,
        description="Also judge pins that are only named like a supply pin, such as VCC, "
        "whatever their electrical type.",
    )
    board: Annotated[
        str | None,
        Field(description="The .kicad_pcb, to also judge how far each capacitor is from its pin."),
    ] = None
    max_capacitor_distance_mm: Annotated[
        float,
        Field(gt=0, allow_inf_nan=False, description="Farthest a capacitor's pad may be, in mm."),
    ] = 5.0


class DecouplingOutput(AuditOutput):
    total_power_pins: int
    pass_count: int
    pcb_distance_checked: bool = Field(
        description="True when the board was given and every passing pin was found on it."
    )


def decoupling(
    circuit: Circuit,
    *,
    include_named: bool = False,
    board: BoardDoc | None = None,
    max_distance_mm: float = 5.0,
) -> Audit:
    audit = Audit("audit_decoupling", circuit, len(circuit.nets.nets))
    total = passed = 0
    alone: list[str] = []
    silent: list[str] = []
    passing: list[tuple[NetPin, NetView]] = []
    for part in circuit.subjects:
        if classify.is_capacitor(part.reference) or not part.fitted:
            continue
        judged = False
        for pin, net in circuit.pins(part):
            named = include_named and classify.is_power_pin_name(pin.name)
            if not named and pin.type != "power_in":
                continue
            judged = True
            if circuit.is_ground(net) or circuit.marked_unconnected(pin):
                continue
            if len(net.pins) < 2:
                alone.append(f"{pin.reference}.{pin.number}")
                continue
            total += 1
            if any(classify.is_capacitor(p.reference) for p in circuit.fitted_parts(net)):
                passed += 1
                passing.append((pin, net))
                continue
            audit.add(
                "error",
                "missing_decoupling",
                f"{_pin(pin)} is supplied by {net.name}, which has no capacitor.",
                "Put a 100 nF ceramic capacitor from this net to ground, close to the pin.",
                net=net,
                pin=pin,
            )
        if not judged and classify.is_ic(part.reference):
            silent.append(part.reference)
    checked = False
    if board is None:
        audit.skip(
            "capacitor_distance_on_board",
            "No board was given. Pass board to judge how far each capacitor is from its pin.",
        )
    else:
        checked = _distances(audit, circuit, passing, board, max_distance_mm)
    audit.extra = {
        "total_power_pins": total,
        "pass_count": passed,
        "pcb_distance_checked": checked,
    }
    if alone:
        audit.skip(
            "power_pins_without_connection",
            f"Nothing else is on the net of {_some(alone)}. ERC reports unconnected pins.",
        )
    if silent:
        audit.skip(
            "parts_without_power_pins",
            f"No pin of {_some(silent)} has the type power_in, so their supply was not judged."
            + ("" if include_named else " include_named_power_pins may find it."),
        )
    return audit


def _distances(
    audit: Audit,
    circuit: Circuit,
    passing: list[tuple[NetPin, NetView]],
    board: BoardDoc,
    limit: float,
) -> bool:
    """Supply pins whose nearest capacitor pad on the same board net is too far away."""
    pads: dict[tuple[str, str], list[PlacedPad]] = defaultdict(list)
    capacitors: dict[str, list[PlacedPad]] = defaultdict(list)
    fitted = {p.reference for p in circuit.parts if p.fitted}
    for footprint in board.footprints():
        for pad in pads_of(footprint, board.layers.copper):
            pads[(pad.reference, pad.number)].append(pad)
            net = board.net_of(pad.node)
            if net and classify.is_capacitor(pad.reference) and pad.reference in fitted:
                capacitors[net].append(pad)
    unknown: list[str] = []
    for pin, net in passing:
        found = pads.get((pin.reference, pin.number), [])
        nets = {board.net_of(p.node) for p in found} - {None}
        near = [
            (math.dist(p.position, c.position), p, c)
            for p in found
            for c in capacitors.get(board.net_of(p.node) or "", [])
        ]
        if not nets or not near:
            unknown.append(f"{pin.reference}.{pin.number}")
            continue
        distance, pad, capacitor = min(near, key=lambda entry: entry[0])
        if distance > limit + 1e-9:
            audit.add(
                "warning",
                "decoupling_capacitor_far",
                f"The nearest capacitor of {_pin(pin)} on the board, {capacitor.reference}, is "
                f"{distance:.1f} mm away.",
                f"Place a capacitor within {limit:g} mm of the pin.",
                net=net,
                pin=pin,
                references=[pin.reference, capacitor.reference],
            )
            audit.findings[-1].location = Place(x=pad.position[0], y=pad.position[1])
    if unknown:
        audit.skip(
            "capacitor_distance_on_board",
            f"The board has no pad, or no capacitor on the pad's net, for {_some(unknown)}. "
            "DRC's schematic parity reports such differences.",
        )
    return not unknown


def _pin(pin: NetPin) -> str:
    return f"{pin.reference} pin {pin.number}" + (f" ({pin.name})" if pin.name else "")


def _some(names: list[str]) -> str:
    more = len(names) - 20
    return ", ".join(names[:20]) + (f" and {more} more" if more > 0 else "")


async def audit_decoupling(args: DecouplingInput, ctx: ToolContext) -> DecouplingOutput:
    circuit = await load_circuit(args.schematic, args.schematic_scope, ctx)
    board = None
    if args.board is not None:
        path = board_path(ctx, args.board)
        warn_if_open([path], ctx)
        board = saved_board(path, ctx)
    audit = decoupling(
        circuit,
        include_named=args.include_named_power_pins,
        board=board,
        max_distance_mm=args.max_capacitor_distance_mm,
    )
    return DecouplingOutput(**audit.fields())


# Connections --------------------------------------------------------------------------------------


class CheckedNets(Record):
    i2c: int
    reset: int


class ConnectionsOutput(AuditOutput):
    checked_nets: CheckedNets


def _other_ends(circuit: Circuit, resistor: Part, net: NetView) -> list[NetView]:
    """The nets that a resistor connects this net to."""
    pins = circuit.pins(resistor)
    elements = {_element(pin) for pin, on in pins if on is net}
    # The pins of a pack of separate resistors are called R1.1 and R1.2.
    separate = None not in elements and len({_element(pin) for pin, _ in pins}) > 1
    return [on for pin, on in pins if on is not net and (not separate or _element(pin) in elements)]


def _element(pin: NetPin) -> str | None:
    element, dot, end = pin.name.rpartition(".")
    return element if dot and end.isdigit() else None


def _pulled(circuit: Circuit, net: NetView) -> tuple[bool, bool]:
    """Whether a resistor pulls the net up to a supply, and whether one pulls it down."""
    up = down = False
    for part in circuit.fitted_parts(net):
        if not classify.is_resistor(part.reference):
            continue
        for other in _other_ends(circuit, part, net):
            if circuit.is_ground(other):
                down = True
            elif circuit.is_rail(other) or any(p.type == "power_out" for p in other.pins):
                up = True
    return up, down


def connections(circuit: Circuit) -> Audit:
    audit = Audit("audit_connections", circuit, len(circuit.nets.nets))
    seen: dict[str, set[str]] = {"i2c": set(), "reset": set()}

    def check(kind: str, pin: NetPin, net: NetView) -> None:
        if net.name in seen[kind] or circuit.marked_unconnected(pin):
            return
        if any(circuit.marked_unconnected(p) for p in net.pins):
            return
        up, down = _pulled(circuit, net)
        if kind == "reset" and not up and (down and not classify.is_active_low(pin.name)):
            return  # an active-high reset that rests low
        seen[kind].add(net.name)
        if up:
            return
        what = "An I2C line" if kind == "i2c" else "An active-low reset"
        state = "is pulled down, not up" if down else "has no pull-up resistor"
        audit.add(
            "warning",
            f"missing_{kind}_pullup",
            f"{_pin(pin)} is on {net.name}, which {state}.",
            f"{what} needs a resistor to the supply of the parts on it, unless one of them has it "
            "built in.",
            net=net,
            pin=pin,
        )

    for part in circuit.subjects:
        if not part.fitted:
            continue
        pins = circuit.pins(part)
        data = [(p, n) for p, n in pins if "SDA" in p.name.upper()]
        clock = [(p, n) for p, n in pins if "SCL" in p.name.upper()]
        if data and clock:
            for pin, net in (*data, *clock):
                check("i2c", pin, net)
        for pin, net in pins:
            # A push-pull output drives its net itself.
            if classify.is_reset(pin.name) and pin.type != "output":
                check("reset", pin, net)
    audit.extra = {"checked_nets": CheckedNets(**{k: len(v) for k, v in seen.items()})}
    _drives(audit, circuit)
    _leds(audit, circuit)
    return audit


#: Pin types that can set the level of a net. A passive pin can, through its part.
DRIVERS = frozenset(
    {
        "output",
        "bidirectional",
        "tri_state",
        "passive",
        "power_out",
        "open_collector",
        "open_emitter",
    }
)
#: Pin types that set the level of a net all the time, so two of them fight.
PUSH_PULL = frozenset({"output", "power_out"})


def _fitted_pins(circuit: Circuit, net: NetView) -> list[NetPin]:
    return [p for p in net.pins if (part := circuit.part(p)) is not None and part.fitted]


def _drives(audit: Audit, circuit: Circuit) -> None:
    """Inputs that nothing drives, and outputs that drive each other (A-REV-04, later phase)."""
    floating: set[str] = set()
    fighting: set[str] = set()
    for part in circuit.subjects:
        if not part.fitted:
            continue
        for pin, net in circuit.pins(part):
            if circuit.marked_unconnected(pin):
                continue
            others = [p for p in _fitted_pins(circuit, net) if p.reference != pin.reference]
            if pin.type == "input" and net.name not in floating:
                driven = circuit.is_rail(net) or circuit.is_ground(net)
                if not driven and not any(p.type in DRIVERS for p in others):
                    floating.add(net.name)
                    alone = "nothing else" if not others else "only inputs"
                    audit.add(
                        "warning",
                        "floating_input",
                        f"{_pin(pin)} is an input, and {net.name} reaches {alone}.",
                        "Connect the input to a driver, or tie it to a fixed level.",
                        net=net,
                        pin=pin,
                    )
            if pin.type in PUSH_PULL and net.name not in fighting:
                rivals = sorted(
                    {p.reference for p in others if p.type in PUSH_PULL}, key=natural_key
                )
                if rivals:
                    fighting.add(net.name)
                    audit.add(
                        "error",
                        "conflicting_outputs",
                        f"{_pin(pin)} and outputs of {', '.join(rivals)} all drive {net.name}.",
                        "Only one push-pull output may drive a net. Separate the outputs, or use "
                        "open-drain outputs with a pull-up.",
                        references=[pin.reference, *rivals],
                        net=net,
                        pin=pin,
                    )


def is_led(part: Part) -> bool:
    prefix = classify.prefix(part.reference)
    if prefix == "LED":
        return True
    library = part.units[0][1].lib_id.rpartition(":")[2]
    return prefix == "D" and ("LED" in library.upper() or "LED" in part.value.upper())


def _leds(audit: Audit, circuit: Circuit) -> None:
    """LEDs whose current nothing limits: no resistor anywhere along their string."""
    done: set[str] = set()
    for part in circuit.subjects:
        if part.reference in done or not part.fitted or not is_led(part):
            continue
        # The LEDs in series with this one, and the nets between and beside them.
        string, nets, queue = {part.reference}, {}, [part]
        while queue:
            current = queue.pop()
            for _, net in circuit.pins(current):
                if id(net) in nets or circuit.is_rail(net) or circuit.is_ground(net):
                    continue
                nets[id(net)] = net
                for other in circuit.fitted_parts(net):
                    if other.reference not in string and is_led(other):
                        string.add(other.reference)
                        queue.append(other)
        done |= string
        members = sorted(string, key=natural_key)
        beside = {
            p.reference: p
            for net in nets.values()
            for p in circuit.fitted_parts(net)
            if p.reference not in string
        }
        if any(classify.is_resistor(r) for r in beside):
            continue
        drivers = sorted((r for r in beside if classify.is_ic(r)), key=natural_key)
        what = "LED" if len(members) == 1 else "LED string"
        if drivers:
            audit.add(
                "info",
                "led_current_unverified",
                f"The {what} {', '.join(members)} has no series resistor. "
                f"{', '.join(drivers)} drives it.",
                "Check that the driver limits the current, as a constant-current driver does.",
                part=part,
                references=members + drivers,
            )
            continue
        audit.add(
            "warning",
            "missing_led_resistor",
            f"Nothing limits the current of the {what} {', '.join(members)}: it has no series "
            "resistor and no driver.",
            "Add a resistor in series with the LED.",
            part=part,
            references=members,
        )


async def audit_connections(args: ScopedInput, ctx: ToolContext) -> ConnectionsOutput:
    circuit = await load_circuit(args.schematic, args.schematic_scope, ctx)
    return ConnectionsOutput(**connections(circuit).fields())


# Supply rails -------------------------------------------------------------------------------------


class RailsInput(ScopedInput):
    bulk_threshold_uf: Annotated[
        float, Field(gt=0, allow_inf_nan=False, description="Smallest bulk capacitor, in uF.")
    ] = 10.0


class Rail(Record):
    net: str
    capacitor_count: int
    bulk_capacitor_count: int
    max_capacitance_uf: float | None
    test_points: list[str]


class RailsOutput(AuditOutput):
    rails: list[Rail]


def power_rails(
    circuit: Circuit,
    *,
    bulk_threshold_uf: float = 10.0,
    budget: Budget | None = None,
) -> Audit:
    audit = Audit("audit_power_rails", circuit, len(circuit.nets.nets))
    subjects = {p.reference for p in circuit.subjects}
    rails: list[Rail] = []
    unparsed: set[str] = set()
    for net in circuit.rails:
        if not any(pin.reference in subjects for pin in net.pins):
            continue
        fitted = circuit.fitted_parts(net)
        capacitors = [p for p in fitted if classify.is_capacitor(p.reference)]
        sizes = [uf for p in capacitors if (uf := classify.microfarads(p.value)) is not None]
        bulk = [uf for uf in sizes if uf >= bulk_threshold_uf * (1 - 1e-9)]
        points = sorted(
            (p.reference for p in fitted if classify.is_test_point(p.reference, p.value)),
            key=natural_key,
        )
        rails.append(
            Rail(
                net=net.name,
                capacitor_count=len(capacitors),
                bulk_capacitor_count=len(bulk),
                max_capacitance_uf=round(max(sizes), 9) if sizes else None,
                test_points=points,
            )
        )
        names = [p.reference for p in capacitors]
        for part in capacitors:
            if classify.microfarads(part.value) is None and part.reference not in unparsed:
                unparsed.add(part.reference)
                audit.add(
                    "info",
                    "unparsed_capacitor_value",
                    f"The value {part.value!r} of {part.reference} is not a capacitance, so it "
                    "does not count as bulk capacitance.",
                    "Write the value like 10uF, 4u7 or 100n.",
                    part=part,
                    net=net,
                )
        if not capacitors:
            audit.add(
                "error",
                "rail_without_capacitor",
                f"The supply rail {net.name} has no capacitor.",
                "Add decoupling and bulk capacitors.",
                net=net,
                references=_parts_on(net),
            )
        elif not bulk:
            audit.add(
                "warning",
                "rail_without_bulk_capacitor",
                f"The supply rail {net.name} has no capacitor of {bulk_threshold_uf:g} uF or more.",
                f"Add a bulk capacitor of at least {bulk_threshold_uf:g} uF.",
                net=net,
                references=names,
            )
        if not points:
            audit.add(
                "info",
                "rail_without_test_point",
                f"The supply rail {net.name} has no test point.",
                "Add a test point to measure the rail.",
                net=net,
            )
    audit.extra = {"rails": rails}
    without = {f.net for f in audit.findings if f.code == "rail_without_capacitor"}
    _regulators(audit, circuit, without)
    _budgets(audit, circuit, budget or Budget(None, "No requirements record was read."), rails)
    if not rails:
        audit.skip("supply_rails", "No net of these parts has a supply name or a power symbol.")
    return audit


def _regulators(audit: Audit, circuit: Circuit, reported: set[str | None]) -> None:
    """Supply outputs, by their pin type, without a capacitor on their net."""
    for part in circuit.subjects:
        if not part.fitted:
            continue
        for pin, net in circuit.pins(part):
            if pin.type != "power_out" or circuit.marked_unconnected(pin):
                continue
            if circuit.is_ground(net) or net.name in reported:
                continue
            if any(classify.is_capacitor(p.reference) for p in circuit.fitted_parts(net)):
                continue
            reported.add(net.name)
            audit.add(
                "warning",
                "regulator_without_output_capacitor",
                f"{_pin(pin)} supplies {net.name}, which has no capacitor.",
                "Most regulators need an output capacitor to be stable. Add the one that the "
                "datasheet asks for.",
                net=net,
                pin=pin,
            )


@dataclass(frozen=True)
class Budget:
    """The requirements record, or why there is none to judge budgets by."""

    record: rec.Requirements | None
    reason: str = ""


def read_budget(circuit: Circuit, ctx: ToolContext) -> Budget:
    project = circuit.hierarchy.project_file
    if project is None:
        return Budget(None, "No project uses this design, so there is no requirements record.")
    file = rec.record_file(ProjectFiles(project), ctx)
    if file.data is None:
        return Budget(
            None,
            "The project has no requirements record with rail budgets. "
            "set_design_requirements creates one.",
        )
    try:
        record, problems = rec.check_record(rec.parse(file.data, file.path))
    except OkmError as exc:
        return Budget(None, f"The requirements record cannot be read: {exc.message}")
    if record is None:
        where = problems[0].path or "/"
        return Budget(None, f"The requirements record is invalid at {where}: {problems[0].reason}")
    return Budget(record)


def _budgets(audit: Audit, circuit: Circuit, budget: Budget, rails: list[Rail]) -> None:
    """Rails whose loads in the requirements record exceed what their source can supply."""
    if budget.record is None:
        audit.skip("current_budget", budget.reason)
        return
    judged: set[str] = set()
    for entry in budget.record.rails:
        try:
            net = circuit.nets.resolve(entry.net)
        except OkmError:
            continue  # check_design_requirements reports names that match no net
        if net.name not in {r.net for r in rails} or entry.capacity_ma is None:
            continue
        judged.add(net.name)
        load = sum(load.max_ma for load in entry.loads)
        if load > entry.capacity_ma:
            audit.add(
                "error",
                "rail_over_budget",
                f"The loads of {net.name} take up to {load:g} mA, but its source supplies "
                f"{entry.capacity_ma:g} mA (requirements record, rail {entry.id}).",
                "Use a stronger supply, or reduce the loads.",
                net=net,
                references=[x.reference for x in entry.loads],
            )
    if unjudged := [r.net for r in rails if r.net not in judged]:
        audit.skip(
            "current_budget",
            "The requirements record gives no capacity for " + _some(unjudged) + ".",
        )


def _parts_on(net: NetView) -> list[str]:
    return list(dict.fromkeys(pin.reference for pin in net.pins))[:20]


async def audit_power_rails(args: RailsInput, ctx: ToolContext) -> RailsOutput:
    circuit = await load_circuit(args.schematic, args.schematic_scope, ctx)
    budget = read_budget(circuit, ctx)
    audit = power_rails(circuit, bulk_threshold_uf=args.bulk_threshold_uf, budget=budget)
    return RailsOutput(**audit.fields())
