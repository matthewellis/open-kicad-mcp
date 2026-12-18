# SPDX-License-Identifier: Apache-2.0
"""Toolset ``sch_wiring``: wires, labels, marks and connections. Spec: schematic.md."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from . import buses, connect, labels, marks, subcircuit, wires

TOOLSET = Toolset(
    name="sch_wiring",
    domain="schematic",
    description="Connect things in schematics: wires, net labels, power symbols, no-connect flags, "
    "junctions, buses, and helpers that put pins on nets or wire them together.",
    tools=(
        ToolSpec(
            name="add_schematic_wire",
            description="Draw one or more wires on a sheet, each a line or polyline of horizontal "
            "and vertical segments. Splits wires and adds junctions where they meet; "
            "refuses to join nets with different names.",
            input=wires.AddWireInput,
            output=wires.AddWireOutput,
            handler=wires.add_schematic_wire,
            mode_class="write",
            access="write-file",
            idempotent=False,
            aliases=(
                "add_wire",
                "batch_add_wire",
                "batch_add_schematic_wires",
            ),
        ),
        ToolSpec(
            name="delete_schematic_wire",
            description="Delete wire segments by UUID or by their end points. Updates the "
            "junctions they leave behind.",
            input=wires.DeleteWireInput,
            output=wires.DeleteWireOutput,
            handler=wires.delete_schematic_wire,
            mode_class="write",
            access="write-file",
            destructive=True,
            aliases=("batch_delete_schematic_wire",),
        ),
        ToolSpec(
            name="split_schematic_wire",
            description="Split a wire in two at a point on it and add a junction there. Refuses a "
            "point where this would make a new connection.",
            input=wires.SplitWireInput,
            output=wires.SplitWireOutput,
            handler=wires.split_schematic_wire,
            mode_class="write",
            access="write-file",
            idempotent=False,
            aliases=("split_wire_at_point",),
        ),
        ToolSpec(
            name="add_schematic_net_label",
            description="Add local, global or hierarchical net labels, or directive labels, at "
            "points or on pins.",
            input=labels.AddLabelInput,
            output=labels.AddLabelOutput,
            handler=labels.add_schematic_net_label,
            mode_class="write",
            access="write-file",
            idempotent=False,
            aliases=("add_schematic_hierarchical_label",),
        ),
        ToolSpec(
            name="delete_schematic_net_label",
            description="Delete labels by UUID, or by net name and position.",
            input=labels.DeleteLabelInput,
            output=labels.DeleteLabelOutput,
            handler=labels.delete_schematic_net_label,
            mode_class="write",
            access="write-file",
            destructive=True,
        ),
        ToolSpec(
            name="edit_schematic_net_label",
            description="Rotate, move or reshape one label, set its fields, or change it to "
            "another kind of label or to text.",
            input=labels.EditLabelInput,
            output=labels.EditLabelOutput,
            handler=labels.edit_schematic_net_label,
            mode_class="write",
            access="write-file",
            aliases=(
                "rotate_schematic_label",
                "move_schematic_net_label",
            ),
        ),
        ToolSpec(
            name="batch_edit_schematic_net_labels",
            description="Rotate or move many labels in one write, or shift every label of one net "
            "by an offset.",
            input=labels.BatchEditLabelsInput,
            output=labels.BatchEditLabelsOutput,
            handler=labels.batch_edit_schematic_net_labels,
            mode_class="write",
            access="write-file",
            idempotent=False,
            aliases=(
                "batch_rotate_labels",
                "move_labels_by_offset",
            ),
        ),
        ToolSpec(
            name="add_power_symbol",
            description="Place power symbols such as GND, +3V3 or PWR_FLAG, at points or on pins.",
            input=marks.AddPowerSymbolInput,
            output=marks.AddPowerSymbolOutput,
            handler=marks.add_power_symbol,
            mode_class="write",
            access="write-file",
            idempotent=False,
        ),
        ToolSpec(
            name="add_no_connect",
            description="Mark one unconnected pin as deliberately not connected.",
            input=marks.AddNoConnectInput,
            output=marks.AddNoConnectOutput,
            handler=marks.add_no_connect,
            mode_class="write",
            access="write-file",
        ),
        ToolSpec(
            name="batch_add_no_connects",
            description="Mark many unconnected pins as deliberately not connected, in one write.",
            input=marks.BatchAddNoConnectsInput,
            output=marks.BatchAddNoConnectsOutput,
            handler=marks.batch_add_no_connects,
            mode_class="write",
            access="write-file",
            aliases=("batch_add_no_connect",),
        ),
        ToolSpec(
            name="delete_no_connect",
            description="Remove no-connect flags by position, pin or UUID.",
            input=marks.DeleteNoConnectInput,
            output=marks.DeleteNoConnectOutput,
            handler=marks.delete_no_connect,
            mode_class="write",
            access="write-file",
            destructive=True,
            aliases=("batch_delete_no_connect",),
        ),
        ToolSpec(
            name="add_junction",
            description="Add junction dots where wires meet. Seldom needed: the other tools add "
            "junctions themselves.",
            input=marks.AddJunctionInput,
            output=marks.AddJunctionOutput,
            handler=marks.add_junction,
            mode_class="write",
            access="write-file",
            aliases=("batch_add_junction",),
        ),
        ToolSpec(
            name="connect_to_net",
            description="Connect one pin, or one point, to a named net with a short wire and a "
            "label or power symbol at its end.",
            input=connect.ConnectToNetInput,
            output=connect.ConnectToNetOutput,
            handler=connect.connect_to_net,
            mode_class="write",
            access="write-file",
        ),
        ToolSpec(
            name="batch_connect_to_net",
            description="Connect many pins to one or several named nets in one write, with labels "
            "on the pins or at the end of short wires. All or none.",
            input=connect.BatchConnectToNetInput,
            output=connect.BatchConnectToNetOutput,
            handler=connect.batch_connect_to_net,
            mode_class="write",
            access="write-file",
            aliases=("batch_connect",),
        ),
        ToolSpec(
            name="connect_pins",
            description="Wire two pins or points with a straight or one-corner route that touches "
            "nothing else.",
            input=connect.ConnectPinsInput,
            output=connect.ConnectPinsOutput,
            handler=connect.connect_pins,
            mode_class="write",
            access="write-file",
            aliases=("add_schematic_connection",),
        ),
        ToolSpec(
            name="batch_connect_pins",
            description="Wire many pin pairs in one write. Later routes avoid earlier ones. All "
            "or none.",
            input=connect.BatchConnectPinsInput,
            output=connect.BatchConnectPinsOutput,
            handler=connect.batch_connect_pins,
            mode_class="write",
            access="write-file",
        ),
        ToolSpec(
            name="connect_passthrough",
            description="Connect pin N of one connector to pin N of another, for all pins, "
            "through nets named <prefix>_<N + offset>.",
            input=connect.ConnectPassthroughInput,
            output=connect.ConnectPassthroughOutput,
            handler=connect.connect_passthrough,
            mode_class="write",
            access="write-file",
        ),
        ToolSpec(
            name="batch_add_and_connect",
            description="Place components and put their pins on nets in one write, to build a "
            "sub-circuit in one call. All or none.",
            input=subcircuit.AddAndConnectInput,
            output=subcircuit.AddAndConnectOutput,
            handler=subcircuit.batch_add_and_connect,
            mode_class="write",
            access="write-file",
            idempotent=False,
        ),
        ToolSpec(
            name="add_schematic_bus",
            description="Draw one or more buses. Name a bus with a label such as D[0..7]; wires "
            "join it through bus entries.",
            input=buses.AddBusInput,
            output=buses.AddBusOutput,
            handler=buses.add_schematic_bus,
            mode_class="write",
            access="write-file",
            idempotent=False,
            aliases=(
                "add_bus",
                "batch_add_bus",
            ),
        ),
        ToolSpec(
            name="add_bus_entry",
            description="Add one diagonal bus entry that links a wire end to a bus.",
            input=buses.AddBusEntryInput,
            output=buses.AddBusEntryOutput,
            handler=buses.add_bus_entry,
            mode_class="write",
            access="write-file",
            idempotent=False,
        ),
        ToolSpec(
            name="connect_pins_to_bus",
            description="Fan pins out to a straight bus that exists: a wire, a bus entry and a "
            "member label for each pin.",
            input=buses.ConnectPinsToBusInput,
            output=buses.ConnectPinsToBusOutput,
            handler=buses.connect_pins_to_bus,
            mode_class="write",
            access="write-file",
            idempotent=False,
        ),
    ),
)
