# SPDX-License-Identifier: Apache-2.0
"""The footprint half of the toolset ``library_authoring``."""

from __future__ import annotations

from open_kicad_mcp.toolsets import ToolSpec

from .authoring_footprints import (
    CreateFootprintFromImageInput,
    CreateFootprintFromImageOutput,
    CreateFootprintInput,
    CreateFootprintOutput,
    Import3dModelInput,
    Import3dModelOutput,
    create_footprint,
    create_footprint_from_image,
    import_3d_model,
)
from .editing_footprints import (
    EditFootprintPadInput,
    EditFootprintPadOutput,
    SetFootprintGraphicsInput,
    SetFootprintGraphicsOutput,
    SetFootprintMetadataInput,
    SetFootprintMetadataOutput,
    SetFootprintModelsInput,
    SetFootprintModelsOutput,
    edit_footprint_pad,
    set_footprint_graphics,
    set_footprint_metadata,
    set_footprint_models,
)

FOOTPRINT_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="create_footprint",
        description="Write a new footprint from a list of pads. Courtyard, silkscreen and "
        "fabrication outlines, texts and a pin 1 mark are generated; each outline can be given as "
        "a rectangle or left out. Lengths in mm, +Y down.",
        input=CreateFootprintInput,
        output=CreateFootprintOutput,
        handler=create_footprint,
        mode_class="write",
        access="write-file",
        idempotent=False,
    ),
    ToolSpec(
        name="create_footprint_from_image",
        description="Trace a PNG or JPEG picture, such as a logo, into a board-only footprint of "
        "filled silkscreen polygons.",
        input=CreateFootprintFromImageInput,
        output=CreateFootprintFromImageOutput,
        handler=create_footprint_from_image,
        mode_class="write",
        access="write-file",
    ),
    ToolSpec(
        name="edit_footprint_pad",
        description="Change the pads of a library footprint: size, shape, place, hole, padstack, "
        "overrides and more. Can also add, delete and renumber pads, or copy one pad's properties "
        "to others. Values that are not given stay.",
        input=EditFootprintPadInput,
        output=EditFootprintPadOutput,
        handler=edit_footprint_pad,
        mode_class="write",
        access="write-file",
    ),
    ToolSpec(
        name="set_footprint_graphics",
        description="Append, replace, delete or clean up the drawing on one layer of a library "
        "footprint: shapes, texts, tables, dimensions, barcodes, rule areas and reference images.",
        input=SetFootprintGraphicsInput,
        output=SetFootprintGraphicsOutput,
        handler=set_footprint_graphics,
        mode_class="write",
        access="write-file",
        destructive=True,
        idempotent=False,
    ),
    ToolSpec(
        name="set_footprint_metadata",
        description="Set the description, tags, attributes, fields, layer setup, overrides, net "
        "ties and jumpers of a library footprint. Everything else stays as it is.",
        input=SetFootprintMetadataInput,
        output=SetFootprintMetadataOutput,
        handler=set_footprint_metadata,
        mode_class="write",
        access="write-file",
    ),
    ToolSpec(
        name="set_footprint_models",
        description="Append, replace, upsert or delete the 3D models of a library footprint.",
        input=SetFootprintModelsInput,
        output=SetFootprintModelsOutput,
        handler=set_footprint_models,
        mode_class="write",
        access="write-file",
        destructive=True,
        idempotent=False,
        aliases=("add_footprint_3d_model",),
    ),
    ToolSpec(
        name="import_3d_model",
        description="Copy a 3D model file into the project and return the ${KIPRJMOD} path to use "
        "in set_footprint_models.",
        input=Import3dModelInput,
        output=Import3dModelOutput,
        handler=import_3d_model,
        mode_class="write",
        access="write-file",
    ),
)
