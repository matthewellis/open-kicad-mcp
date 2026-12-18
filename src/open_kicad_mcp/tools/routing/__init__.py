# SPDX-License-Identifier: Apache-2.0
"""Tool domain: routing. Spec: docs/spec/01-tools/routing.md. Each toolset has its own modules."""

from open_kicad_mcp.toolsets import Toolset

from .autoroute_toolset import AUTOROUTE
from .routing import ROUTING

TOOLSETS: list[Toolset] = [ROUTING, AUTOROUTE]
