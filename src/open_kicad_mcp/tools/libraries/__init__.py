# SPDX-License-Identifier: Apache-2.0
"""Tool domain: libraries. Spec: docs/spec/01-tools/libraries.md."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from .authoring_footprint_specs import FOOTPRINT_TOOLS
from .authoring_symbols import SYMBOL_TOOLS
from .authoring_tables import TABLE_TOOLS
from .checking import CHECK_TOOL
from .comparing import COMPARE_TOOL
from .converting import CONVERT_TOOL
from .duplicates import FindDuplicatesInput, FindDuplicatesOutput, find_duplicate_symbols
from .editing_symbols import SYMBOL_EDIT_TOOLS
from .external import EXTERNAL_TOOL
from .footprints import (
    FootprintInfoInput,
    FootprintInfoOutput,
    ListLibraryFootprintsInput,
    ListLibraryFootprintsOutput,
    SearchFootprintsInput,
    SearchFootprintsOutput,
    get_footprint_info,
    list_library_footprints,
    search_footprints,
)
from .generating import GENERATE_TOOL
from .initialize import INITIALIZE_TOOL
from .managing_footprints import MANAGE_FOOTPRINT_TOOLS
from .pcm import PCM_TOOLSET
from .symbols import (
    ListLibrarySymbolsInput,
    ListLibrarySymbolsOutput,
    ListSymbolPinsInput,
    ListSymbolPinsOutput,
    SearchSymbolsInput,
    SearchSymbolsOutput,
    SymbolInfoInput,
    SymbolInfoOutput,
    get_symbol_info,
    list_library_symbols,
    list_symbol_pins,
    search_symbols,
)
from .tables import (
    ListFootprintLibrariesInput,
    ListFootprintLibrariesOutput,
    ListLibrariesInput,
    ListLibraryTableInput,
    ListLibraryTableOutput,
    ListSymbolLibrariesOutput,
    list_footprint_libraries,
    list_library_table,
    list_symbol_libraries,
)

TOOLSETS: list[Toolset] = [
    Toolset(
        name="libraries",
        domain="libraries",
        description="Find and inspect symbol and footprint libraries, their items and tables.",
        tools=(
            ToolSpec(
                name="list_footprint_libraries",
                description="List the footprint libraries KiCad would see, from the global and "
                "the project's library table, and optionally .pretty folders found by scanning.",
                input=ListFootprintLibrariesInput,
                output=ListFootprintLibrariesOutput,
                handler=list_footprint_libraries,
                aliases=("list_libraries",),
            ),
            ToolSpec(
                name="list_symbol_libraries",
                description="List the symbol libraries KiCad would see, from the global and the "
                "project's library table.",
                input=ListLibrariesInput,
                output=ListSymbolLibrariesOutput,
                handler=list_symbol_libraries,
            ),
            ToolSpec(
                name="list_library_table",
                description="Show every row of one library table file as written, with each "
                "path resolved and checked. Use it to find stale rows before editing a table.",
                input=ListLibraryTableInput,
                output=ListLibraryTableOutput,
                handler=list_library_table,
            ),
            ToolSpec(
                name="search_footprints",
                description="Find footprints by name, and optionally by description and tags, "
                "in all registered libraries or in one. Exact names come first.",
                input=SearchFootprintsInput,
                output=SearchFootprintsOutput,
                handler=search_footprints,
            ),
            ToolSpec(
                name="search_symbols",
                description="Find schematic symbols by name, value, LCSC number, part number, "
                "keywords, description, manufacturer or category, best match first.",
                input=SearchSymbolsInput,
                output=SearchSymbolsOutput,
                handler=search_symbols,
            ),
            ToolSpec(
                name="list_library_footprints",
                description="List the footprints in one library.",
                input=ListLibraryFootprintsInput,
                output=ListLibraryFootprintsOutput,
                handler=list_library_footprints,
            ),
            ToolSpec(
                name="list_library_symbols",
                description="List the symbols in one library, optionally with their values, "
                "descriptions, part numbers, and unit and pin counts.",
                input=ListLibrarySymbolsInput,
                output=ListLibrarySymbolsOutput,
                handler=list_library_symbols,
                aliases=("list_symbols_in_library",),
            ),
            ToolSpec(
                name="get_footprint_info",
                description="Describe one library footprint: attributes, layers, courtyard size "
                "and 3D models, and optionally its pads and graphics. Coordinates are relative "
                "to the footprint's anchor, +Y down.",
                input=FootprintInfoInput,
                output=FootprintInfoOutput,
                handler=get_footprint_info,
            ),
            ToolSpec(
                name="get_symbol_info",
                description="Describe one library symbol: properties, units and pins, with "
                "those inherited from a parent symbol filled in. Coordinates have +Y up.",
                input=SymbolInfoInput,
                output=SymbolInfoOutput,
                handler=get_symbol_info,
            ),
            ToolSpec(
                name="list_symbol_pins",
                description="List the pins of one or many library symbols: number, name, type "
                "and connection point, plus the pin and body extents. Coordinates have +Y up. "
                "Use it before placing and wiring symbols.",
                input=ListSymbolPinsInput,
                output=ListSymbolPinsOutput,
                handler=list_symbol_pins,
                aliases=("batch_list_symbol_pins",),
            ),
            ToolSpec(
                name="find_duplicate_symbols",
                description="Find symbols in one library that are probably the same part under "
                "different names, count where they are placed, and suggest which to keep.",
                input=FindDuplicatesInput,
                output=FindDuplicatesOutput,
                handler=find_duplicate_symbols,
            ),
            COMPARE_TOOL,
            CHECK_TOOL,
        ),
    ),
    Toolset(
        name="library_authoring",
        domain="libraries",
        description="Register libraries, and create and edit symbols and footprints.",
        tools=(
            *TABLE_TOOLS,
            INITIALIZE_TOOL,
            *SYMBOL_TOOLS,
            *SYMBOL_EDIT_TOOLS,
            *FOOTPRINT_TOOLS,
            *MANAGE_FOOTPRINT_TOOLS,
            EXTERNAL_TOOL,
            CONVERT_TOOL,
            GENERATE_TOOL,
        ),
    ),
    PCM_TOOLSET,
]
