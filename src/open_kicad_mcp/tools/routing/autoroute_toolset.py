# SPDX-License-Identifier: Apache-2.0
"""The ``autoroute`` toolset."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from . import autoroute as a
from . import autoroute_apply as b

AUTOROUTE = Toolset(
    name="autoroute",
    domain="routing",
    description="Autorouting with a local Freerouting: Specctra DSN export, routing, and a "
    "checked import of the result.",
    tools=(
        ToolSpec(
            name="check_freerouting",
            description="Say whether local autorouting is possible: the Freerouting JAR, the "
            "Java that runs it, and which interface will be used.",
            input=a.CheckFreeroutingInput,
            output=a.CheckFreeroutingOutput,
            handler=a.check_freerouting,
            access="external",
        ),
        ToolSpec(
            name="export_specctra_dsn",
            description="Write a Specctra DSN of the board with a manifest that maps it back. "
            "Boards outside the supported profile are refused with every reason.",
            input=a.ExportSpecctraDsnInput,
            output=a.ExportSpecctraDsnOutput,
            handler=a.export_specctra_dsn,
            mode_class="export",
            access="write-file",
            aliases=("export_dsn",),
        ),
        ToolSpec(
            name="route_specctra_dsn",
            description="Route a DSN with the local Freerouting into a new SES file.",
            input=a.RouteSpecctraDsnInput,
            output=a.RouteSpecctraDsnOutput,
            handler=a.route_specctra_dsn,
            mode_class="export",
            access="external",
            idempotent=False,
            time_needed=lambda args: args.overall_timeout_seconds + 60,
        ),
        ToolSpec(
            name="plan_specctra_ses_import",
            description="Check a routed SES against its manifest and the board, and list "
            "exactly what an import would create. Nothing is changed.",
            input=a.PlanSpecctraSesImportInput,
            output=a.PlanSpecctraSesImportOutput,
            handler=a.plan_specctra_ses_import,
        ),
        ToolSpec(
            name="apply_specctra_ses",
            description="Import a planned SES in one step, after DRC of a candidate copy "
            "found no errors on the imported copper. The board is not saved.",
            input=b.ApplySpecctraSesInput,
            output=b.ApplySpecctraSesOutput,
            handler=b.apply_specctra_ses,
            mode_class="write",
            access="write-live",
            idempotent=False,
            aliases=("import_ses",),
        ),
        ToolSpec(
            name="autoroute",
            description="Export, route once or best of N, plan and, unless apply is false, "
            "import with the DRC gate, in one call.",
            input=b.AutorouteInput,
            output=b.AutorouteOutput,
            handler=b.autoroute,
            mode_class="write",
            access="write-live",
            idempotent=False,
            time_needed=b.needed,
        ),
    ),
)
