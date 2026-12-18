# SPDX-License-Identifier: Apache-2.0
"""Tool and toolset declarations, and domain discovery.

Each tool domain is a package under ``open_kicad_mcp.tools`` that exports
``TOOLSETS: list[Toolset]``. Domains are discovered automatically, so they can be
built in parallel with no shared registry file to edit.
"""

from __future__ import annotations

import importlib
import pkgutil
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, Literal

from mcp import types
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from .server import ToolContext

ModeClass = Literal["read", "export", "write"]
Access = Literal["read", "write-file", "write-live", "write-project-file", "external"]

MODE_ALLOWS: dict[str, frozenset[str]] = {
    "readonly": frozenset({"read"}),
    "manufacturing": frozenset({"read", "export"}),
    "write": frozenset({"read", "export", "write"}),
}


class ToolInput(BaseModel):
    """Base of every input model: closed, and without silent type conversion."""

    model_config = ConfigDict(extra="forbid", strict=True)


class Record(BaseModel):
    """Base of the objects nested inside an output."""

    model_config = ConfigDict(extra="forbid")


class Notice(Record):
    code: str
    message: str


class ToolOutput(Record):
    """Base of every output model."""

    warnings: list[Notice] = Field(default_factory=list[Notice])


@dataclass(frozen=True)
class ToolSpec:
    """One tool. ``handler`` takes the validated input model and a ``ToolContext``."""

    name: str
    description: str
    input: type[ToolInput]
    output: type[ToolOutput]
    handler: Callable[[Any, ToolContext], Awaitable[ToolOutput]]
    mode_class: ModeClass = "read"
    access: Access = "read"
    destructive: bool = False
    idempotent: bool = True
    open_world: bool = False
    title: str | None = None
    aliases: tuple[str, ...] = ()
    #: How many seconds a call may need, when that can be more than the server's usual limit.
    time_needed: Callable[[Any], float] | None = None
    #: Only for tools that change server visibility yet belong to mode class ``read``.
    read_only: bool | None = None

    @property
    def summary(self) -> str:
        return re.split(r"(?<=[.!?])\s", self.description.strip(), maxsplit=1)[0]

    @cached_property
    def definition(self) -> types.Tool:
        read_only = self.mode_class == "read" if self.read_only is None else self.read_only
        return types.Tool(
            name=self.name,
            title=self.title,
            description=self.description,
            input_schema=self.input.model_json_schema(),
            output_schema=self.output.model_json_schema(mode="serialization"),
            annotations=types.ToolAnnotations(
                read_only_hint=read_only,
                destructive_hint=self.destructive,
                idempotent_hint=self.idempotent,
                open_world_hint=self.open_world,
            ),
        )


@dataclass(frozen=True)
class Toolset:
    """A named group of tools that is loaded and listed together."""

    name: str
    domain: str
    description: str
    tools: tuple[ToolSpec, ...]


#: Registry order: the table in docs/spec/01-tools/README.md.
TOOLSET_ORDER: list[str] = [
    "project",
    "editor",
    "import",
    "vcs",
    "config",
    "kicad_settings",
    "sch_edit",
    "sch_wiring",
    "sch_analysis",
    "sch_layout",
    "sch_hierarchy",
    "templates",
    "design_blocks",
    "simulation",
    "drawing_sheets",
    "pcb_board",
    "pcb_footprints",
    "routing",
    "autoroute",
    "placement",
    "libraries",
    "library_authoring",
    "pcm",
    "verification",
    "export",
    "manufacturing",
    "jobsets",
    "gerber",
    "parts",
    "parts_online",
    "review",
    "calculators",
]


def discover() -> list[Toolset]:
    """Import every domain package under ``open_kicad_mcp.tools`` and collect its toolsets."""
    from . import tools as tools_pkg

    found: list[Toolset] = []
    for mod in pkgutil.iter_modules(tools_pkg.__path__):
        if mod.ispkg and not mod.name.startswith("_"):
            module = importlib.import_module(f"{tools_pkg.__name__}.{mod.name}")
            found.extend(getattr(module, "TOOLSETS", []))
    unknown = [t.name for t in found if t.name not in TOOLSET_ORDER]
    if unknown:
        raise RuntimeError(f"toolsets missing from TOOLSET_ORDER: {unknown}")
    return sorted(found, key=lambda t: TOOLSET_ORDER.index(t.name))


class Registry:
    """Lookup and visibility over the meta-tools and toolsets."""

    def __init__(self, meta: Iterable[ToolSpec], toolsets: Iterable[Toolset]) -> None:
        self.meta = tuple(meta)
        listed = list(toolsets)
        self.toolsets = {t.name: t for t in listed}
        self.tools: dict[str, tuple[ToolSpec, str | None]] = {}
        entries = [(tool, None) for tool in self.meta]
        entries += [(tool, toolset.name) for toolset in listed for tool in toolset.tools]
        for tool, owner in entries:
            if tool.name in self.tools:
                raise RuntimeError(f"duplicate tool name: {tool.name}")
            if not re.fullmatch(r"[a-z][a-z0-9]*(_[a-z0-9]+)*", tool.name):
                raise RuntimeError(f"tool name is not snake_case: {tool.name}")
            self.tools[tool.name] = (tool, owner)
        if len(self.toolsets) != len(listed):
            raise RuntimeError("duplicate toolset names")

    def permitted(self, toolset: str, mode: str) -> list[ToolSpec]:
        return [t for t in self.toolsets[toolset].tools if t.mode_class in MODE_ALLOWS[mode]]

    def visible(self, loaded: Iterable[str], mode: str) -> list[ToolSpec]:
        return [*self.meta, *(t for name in loaded for t in self.permitted(name, mode))]
