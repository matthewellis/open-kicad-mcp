# SPDX-License-Identifier: Apache-2.0
"""Read-only ``okm://`` resources (00-architecture §8.4). Each mirrors one read tool.

Paths are URL-encoded absolute paths in one segment, e.g. ``okm://project/%2Fhome%2Fa%2Fp.kicad_pro``.
A read runs the tool with the same checks as a call, whichever toolsets are loaded.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from mcp import types
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError

from .errors import OkmError

if TYPE_CHECKING:
    from .server import OkmServer, ToolContext

MIME = "application/json"


@dataclass(frozen=True)
class Template:
    host: str  #: the part after okm://
    shape: tuple[str, ...]  #: the path segments; "*" is the parameter
    tool: str
    argument: str
    name: str
    description: str

    @property
    def uri_template(self) -> str:
        parameter = "{lib_id}" if self.host == "library" else "{path}"
        path = "/".join(parameter if s == "*" else s for s in self.shape)
        return f"okm://{self.host}/{path}"


TEMPLATES = (
    Template("project", ("*",), "open_project", "project", "project", "A project descriptor."),
    Template(
        "schematic",
        ("*", "components"),
        "list_schematic_components",
        "schematic",
        "schematic_components",
        "The placed symbols of a schematic.",
    ),
    Template(
        "schematic",
        ("*", "nets"),
        "list_schematic_nets",
        "schematic",
        "schematic_nets",
        "The nets of a schematic.",
    ),
    Template(
        "board", ("*", "summary"), "get_board_info", "board", "board_summary", "A board summary."
    ),
    Template(
        "library",
        ("symbol", "*"),
        "get_symbol_info",
        "symbol",
        "library_symbol",
        "A library symbol, by Lib:Name.",
    ),
    Template(
        "library",
        ("footprint", "*"),
        "get_footprint_info",
        "footprint",
        "library_footprint",
        "A library footprint, by Lib:Name.",
    ),
)


def resource_templates(server: OkmServer) -> list[types.ResourceTemplate]:
    return [
        types.ResourceTemplate(
            name=t.name, uri_template=t.uri_template, description=t.description, mime_type=MIME
        )
        for t in TEMPLATES
        if t.tool in server.registry.tools
    ]


def _match(uri: str) -> tuple[Template, str] | None:
    parts = urlsplit(uri)
    if parts.scheme != "okm" or parts.query or parts.fragment:
        return None
    segments = parts.path.split("/")[1:]
    for template in TEMPLATES:
        if template.host != parts.netloc or len(segments) != len(template.shape):
            continue
        values = [s for s, want in zip(segments, template.shape, strict=True) if want == "*"]
        fixed = all(s == w for s, w in zip(segments, template.shape, strict=True) if w != "*")
        if fixed and values and values[0]:
            return template, unquote(values[0])
    return None


async def read_resource(
    server: OkmServer, context: ToolContext, uri: str
) -> types.ReadResourceResult:
    """The JSON that the resource's tool returns. Tool errors become protocol errors."""
    found = _match(uri)
    if found is None or found[0].tool not in server.registry.tools:
        raise MCPError(types.INVALID_PARAMS, f"Unknown resource: {uri}", {"uri": uri})
    template, value = found
    tool = server.registry.tools[template.tool][0]
    try:
        request = tool.input.model_validate({template.argument: value})
        output = await tool.handler(request, context)
    except ValidationError as exc:
        raise MCPError(types.INVALID_PARAMS, str(exc.errors()[0]["msg"]), {"uri": uri}) from exc
    except OkmError as exc:
        raise MCPError(types.INVALID_PARAMS, exc.message, {"uri": uri, **exc.to_dict()}) from exc
    output.warnings = [*context.warnings, *output.warnings]
    body: dict[str, Any] = output.model_dump(mode="json", by_alias=True)
    text = json.dumps(body, ensure_ascii=False)
    return types.ReadResourceResult(
        contents=[types.TextResourceContents(uri=uri, mime_type=MIME, text=text)]
    )
