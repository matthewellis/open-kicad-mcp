# SPDX-License-Identifier: Apache-2.0
"""Toolset ``sch_analysis``: what is connected to what. Spec: docs/spec/01-tools/schematic.md."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from . import nets, repair, sheet

TOOLSET = Toolset(
    name="sch_analysis",
    domain="schematic",
    description="Trace nets and pins in schematics, find loose ends, shorts and single-pin nets, "
    "and repair wire ends that just miss their target.",
    tools=(
        ToolSpec(
            name="list_schematic_wires",
            description="List the wires of one sheet, and its buses if asked, with their UUIDs "
            "and end points.",
            input=sheet.ListWiresInput,
            output=sheet.ListWiresOutput,
            handler=sheet.list_schematic_wires,
        ),
        ToolSpec(
            name="list_schematic_nets",
            description="List the net names that labels and power symbols give on a sheet or in "
            "the whole design, and the pins on each net if asked.",
            input=nets.ListNetsInput,
            output=nets.ListNetsOutput,
            handler=nets.list_schematic_nets,
        ),
        ToolSpec(
            name="list_schematic_labels",
            description="List every local, global and hierarchical label and every power symbol "
            "on one sheet, with its position.",
            input=sheet.ListLabelsInput,
            output=sheet.ListLabelsOutput,
            handler=sheet.list_schematic_labels,
        ),
        ToolSpec(
            name="get_net_connections",
            description="Get every component pin and label on one net, across all sheets of the "
            "design.",
            input=nets.NetConnectionsInput,
            output=nets.NetConnectionsOutput,
            handler=nets.get_net_connections,
        ),
        ToolSpec(
            name="get_net_connectivity",
            description="Get what is drawn of one net on one sheet: wires, labels, junctions, T "
            "contacts and pins. Use it to see why a connection is missing.",
            input=sheet.NetConnectivityInput,
            output=sheet.NetConnectivityOutput,
            handler=sheet.get_net_connectivity,
        ),
        ToolSpec(
            name="get_pin_connections",
            description="Get the net of one component pin and the other pins on that net.",
            input=nets.PinConnectionsInput,
            output=nets.PinConnectionsOutput,
            handler=nets.get_pin_connections,
            aliases=("get_pin_net_name",),
        ),
        ToolSpec(
            name="get_component_nets",
            description="Get every pin of one component, over all its units, with its net.",
            input=nets.ComponentNetsInput,
            output=nets.ComponentNetsOutput,
            handler=nets.get_component_nets,
        ),
        ToolSpec(
            name="get_net_components",
            description="Get the components on one net, each with its pins on that net.",
            input=nets.NetComponentsInput,
            output=nets.NetComponentsOutput,
            handler=nets.get_net_components,
        ),
        ToolSpec(
            name="trace_from_point",
            description="Tell what is at a sheet position or pin, and everything joined to it on "
            "that sheet, with the net name.",
            input=sheet.TraceInput,
            output=sheet.TraceOutput,
            handler=sheet.trace_from_point,
            aliases=("get_wire_connections", "get_net_at_point"),
        ),
        ToolSpec(
            name="get_connected_items",
            description="Get the wires, labels and other components that each pin of a component "
            "reaches on one sheet.",
            input=sheet.ConnectedItemsInput,
            output=sheet.ConnectedItemsOutput,
            handler=sheet.get_connected_items,
        ),
        ToolSpec(
            name="find_orphan_items",
            description="Find loose ends on one sheet: dangling wire ends, floating labels, "
            "labels that reach no pin, unconnected pins, and T contacts without a junction.",
            input=sheet.OrphansInput,
            output=sheet.OrphansOutput,
            handler=sheet.find_orphan_items,
            aliases=("find_orphaned_wires", "list_floating_labels"),
        ),
        ToolSpec(
            name="find_shorted_nets",
            description="Find nets that carry two or more different names.",
            input=sheet.ShortsInput,
            output=sheet.ShortsOutput,
            handler=sheet.find_shorted_nets,
        ),
        ToolSpec(
            name="find_single_pin_nets",
            description="Find named nets that reach at most one component pin, which often means "
            "a typo or a missing connection.",
            input=nets.SinglePinInput,
            output=nets.SinglePinOutput,
            handler=nets.find_single_pin_nets,
        ),
        ToolSpec(
            name="validate_wire_connections",
            description="Check that every wire end on a sheet is attached to something.",
            input=sheet.SheetInput,
            output=sheet.ValidateWiresOutput,
            handler=sheet.validate_wire_connections,
        ),
        ToolSpec(
            name="validate_component_connections",
            description="Check that every component pin on a sheet is connected or marked as not "
            "connected.",
            input=sheet.ValidateComponentsInput,
            output=sheet.ValidateComponentsOutput,
            handler=sheet.validate_component_connections,
        ),
        ToolSpec(
            name="get_netlist_summary",
            description="Get the design's components with their pins and nets, and its nets with "
            "their pins. Writes no file.",
            input=nets.NetlistSummaryInput,
            output=nets.NetlistSummaryOutput,
            handler=nets.get_netlist_summary,
            aliases=("export_netlist_summary",),
        ),
        ToolSpec(
            name="fix_connectivity",
            description="Move dangling wire ends that lie within a small distance of one pin, "
            "label or wire end onto it. Plans by default; apply with the plan_revision.",
            input=repair.FixInput,
            output=repair.FixOutput,
            handler=repair.fix_connectivity,
            mode_class="write",
            access="write-file",
        ),
    ),
)
