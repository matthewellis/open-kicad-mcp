# SPDX-License-Identifier: Apache-2.0
"""Toolset ``templates``: built-in sub-circuits. Spec: docs/spec/01-tools/schematic.md."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from . import apply, browse

TOOLSET = Toolset(
    name="templates",
    domain="schematic",
    description="Find standard sub-circuits such as a regulator or a USB-C input, and place "
    "their parts on a sheet, wired or with a wiring checklist.",
    tools=(
        ToolSpec(
            name="list_template_categories",
            description="List the categories of the built-in circuit templates.",
            input=browse.CategoriesInput,
            output=browse.CategoriesOutput,
            handler=browse.list_template_categories,
        ),
        ToolSpec(
            name="search_templates",
            description="Find circuit templates by words in their name, description or tags.",
            input=browse.SearchInput,
            output=browse.SearchOutput,
            handler=browse.search_templates,
        ),
        ToolSpec(
            name="get_template",
            description="Get a circuit template in full: parts, connections and design notes.",
            input=browse.GetTemplateInput,
            output=browse.GetTemplateOutput,
            handler=browse.get_template,
        ),
        ToolSpec(
            name="apply_template",
            description="Place the parts of a circuit template on a sheet with new designators, "
            "and connect them or get a checklist of the pins to connect.",
            input=apply.ApplyTemplateInput,
            output=apply.ApplyTemplateOutput,
            handler=apply.apply_template,
            mode_class="write",
            access="write-file",
            idempotent=False,
        ),
    ),
)
