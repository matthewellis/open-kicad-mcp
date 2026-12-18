# SPDX-License-Identifier: Apache-2.0
"""Tool domain: parts sourcing. Spec: docs/spec/01-tools/parts-sourcing.md."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from .database import (
    DownloadInput,
    DownloadOutput,
    StatsInput,
    StatsOutput,
    download_jlcpcb_database,
    get_jlcpcb_database_stats,
)
from .datasheets import DatasheetInput, DatasheetOutput, get_datasheet_url
from .digikey import (
    CheckLibraryInput,
    CheckLibraryOutput,
    SearchPartsInput,
    SearchPartsOutput,
    TestConnectionInput,
    TestConnectionOutput,
    digikey_check_library_availability,
    digikey_search_parts,
    digikey_test_connection,
)
from .enrich import EnrichInput, EnrichOutput, enrich_datasheets
from .qualify import QualifyInput, QualifyOutput, qualify_part
from .registry import (
    DownloadRegistryPartInput,
    DownloadRegistryPartOutput,
    GetRegistryPartInput,
    GetRegistryPartOutput,
    SearchRegistryInput,
    SearchRegistryOutput,
    download_registry_part,
    get_registry_part,
    search_parts_registry,
)
from .search import (
    AlternativesInput,
    AlternativesOutput,
    GetPartInput,
    GetPartOutput,
    SearchInput,
    SearchOutput,
    get_jlcpcb_part,
    search_jlcpcb_parts,
    suggest_jlcpcb_alternatives,
)
from .selection import SelectionInput, SelectionOutput, set_part_selection

TOOLSETS: list[Toolset] = [
    Toolset(
        name="parts",
        domain="parts_sourcing",
        description="Find orderable JLCPCB and LCSC parts in a local catalogue, check them, and "
        "record datasheets and part choices in the schematic.",
        tools=(
            ToolSpec(
                name="download_jlcpcb_database",
                description="Download a published JLCPCB parts feed into the local catalogue; "
                "switched off unless OKM_ENABLE_JLCPCB=1. Downloads hundreds of megabytes and "
                "takes minutes. An existing catalogue stays unless force is set.",
                input=DownloadInput,
                output=DownloadOutput,
                handler=download_jlcpcb_database,
                mode_class="write",
                access="external",
                destructive=True,
                idempotent=False,
                open_world=True,
            ),
            ToolSpec(
                name="get_jlcpcb_database_stats",
                description="Report whether the local JLCPCB parts catalogue exists, and its "
                "size, source and age.",
                input=StatsInput,
                output=StatsOutput,
                handler=get_jlcpcb_database_stats,
            ),
            ToolSpec(
                name="search_jlcpcb_parts",
                description="Search the local JLCPCB catalogue by words, category, package, "
                "manufacturer, stock and price. Exact part numbers come first, then Basic parts. "
                "Stock and prices are those of the snapshot.",
                input=SearchInput,
                output=SearchOutput,
                handler=search_jlcpcb_parts,
            ),
            ToolSpec(
                name="get_jlcpcb_part",
                description="Get one LCSC part from the local catalogue, with the price for a "
                "quantity and matching KiCad footprints.",
                input=GetPartInput,
                output=GetPartOutput,
                handler=get_jlcpcb_part,
            ),
            ToolSpec(
                name="suggest_jlcpcb_alternatives",
                description="Suggest orderable parts for an LCSC part, or for a value and a KiCad "
                "footprint. Ranks by library tier, price and stock. Compares only package, value "
                "and category: check the ratings with qualify_part.",
                input=AlternativesInput,
                output=AlternativesOutput,
                handler=suggest_jlcpcb_alternatives,
            ),
            ToolSpec(
                name="qualify_part",
                description="Check LCSC parts, in order of preference, against a package, value, "
                "ratings, stock and price, and return the first that meets them all. A rating "
                "that the catalogue does not state makes a part uncheckable, never qualified.",
                input=QualifyInput,
                output=QualifyOutput,
                handler=qualify_part,
            ),
            ToolSpec(
                name="get_datasheet_url",
                description="Find the datasheet address for an LCSC number or a manufacturer "
                "part number. Only the lcsc_api source uses the network.",
                input=DatasheetInput,
                output=DatasheetOutput,
                handler=get_datasheet_url,
                open_world=True,
            ),
            ToolSpec(
                name="enrich_datasheets",
                description="Fill empty Datasheet fields of schematic symbols that carry an LCSC "
                "number, across the whole design. Starts as a dry run; send its plan_revision "
                "to apply.",
                input=EnrichInput,
                output=EnrichOutput,
                handler=enrich_datasheets,
                mode_class="write",
                access="write-file",
                open_world=True,
            ),
            ToolSpec(
                name="set_part_selection",
                description="Record a part choice: check an LCSC part against a placed symbol, "
                "write its part number, manufacturer and LCSC number on the symbol, and keep "
                "dated evidence of the checks in the project's .okm folder.",
                input=SelectionInput,
                output=SelectionOutput,
                handler=set_part_selection,
                mode_class="write",
                access="write-file",
            ),
        ),
    ),
    Toolset(
        name="parts_online",
        domain="parts_sourcing",
        description="Online part services, each switched off unless enabled: an open parts "
        "registry of ready KiCad parts, and Digi-Key search with live stock and prices.",
        tools=(
            ToolSpec(
                name="search_parts_registry",
                description="Search an open parts registry for a ready, verified KiCad symbol, "
                "footprint or 3D model before drawing one; switched off unless "
                "OKM_ENABLE_PARTS_REGISTRY=1 and OKM_PARTS_REGISTRY_URL is set.",
                input=SearchRegistryInput,
                output=SearchRegistryOutput,
                handler=search_parts_registry,
                access="external",
                open_world=True,
            ),
            ToolSpec(
                name="get_registry_part",
                description="Get one parts-registry record: description, licence, datasheet, "
                "parameters and its files; switched off unless OKM_ENABLE_PARTS_REGISTRY=1.",
                input=GetRegistryPartInput,
                output=GetRegistryPartOutput,
                handler=get_registry_part,
                access="external",
                open_world=True,
            ),
            ToolSpec(
                name="download_registry_part",
                description="Download a registry part's footprint, symbol library or 3D model "
                "into an existing folder. Only from the registry's own or allowed hosts, at most "
                "50 MiB; does not register libraries. Marked destructive because overwrite: true "
                "replaces an existing file; without it an existing file is refused. Switched off "
                "unless OKM_ENABLE_PARTS_REGISTRY=1.",
                input=DownloadRegistryPartInput,
                output=DownloadRegistryPartOutput,
                handler=download_registry_part,
                mode_class="write",
                destructive=True,
                access="external",
                open_world=True,
            ),
            ToolSpec(
                name="digikey_test_connection",
                description="Check the Digi-Key credentials and locale with one small search; "
                "switched off unless OKM_ENABLE_DIGIKEY=1.",
                input=TestConnectionInput,
                output=TestConnectionOutput,
                handler=digikey_test_connection,
                access="external",
                open_world=True,
            ),
            ToolSpec(
                name="digikey_search_parts",
                description="Search Digi-Key by part number or phrase, with live stock, prices, "
                "lifecycle and packaging variations; switched off unless OKM_ENABLE_DIGIKEY=1.",
                input=SearchPartsInput,
                output=SearchPartsOutput,
                handler=digikey_search_parts,
                access="external",
                open_world=True,
            ),
            ToolSpec(
                name="digikey_check_library_availability",
                description="Check each symbol of a symbol library against Digi-Key: active, in "
                "stock and orderable, by its Digi-Key number or MPN. Switched off unless "
                "OKM_ENABLE_DIGIKEY=1.",
                input=CheckLibraryInput,
                output=CheckLibraryOutput,
                handler=digikey_check_library_availability,
                access="external",
                open_world=True,
            ),
        ),
    ),
]
